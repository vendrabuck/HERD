"""The FRR lab node says plainly when zebra is down, and the reason is on record
(issue #1837). No lab, no Docker: parsers over the lab's files plus the zebra
pre-flight with its `docker exec` faked.

A nightly run lost zebra one second after the FRR node booted. The node was
still reported healthy, three FRR feature tests failed on route assertions that
said nothing about zebra, and zebra's own reason was nowhere. Four things close
that, each pinned here:

1. The healthcheck asks zebra. `frr_healthcheck_problems` reads the FRR
   service's healthcheck in infra/nos-test/docker-compose.yml and passes only a
   `CMD-SHELL` test whose command contains no `||` and no `;` and has, as one
   of its `&&`-joined parts, `vtysh -c 'show ip route summary'` (the vtysh
   binary as `vtysh` or `/usr/bin/vtysh`, quoting free) followed by nothing but
   redirections to `/dev/null` or of one descriptor to another (`>/dev/null`,
   `2>&1`, `&>/dev/null`). The asked command must be the one the pre-flight
   below asks (`_frr_daemons.ZEBRA_PROBE`).
2. zebra and staticd log to files. `daemon_log_problems` reads
   infra/nos-test/frr/Dockerfile and requires, for zebra and for staticd, a
   `sed` that appends `--log file:<path>` to that daemon's options line in
   /etc/frr/daemons and an `&& grep -qx` of the result (so the build fails when
   the sed matched nothing), every path under /var/log/frr, and
   `mkdir -p /var/log/frr`. No file under infra/nos-test is named frr.conf and
   no non-comment line of the Dockerfile or start.sh names one: an frr.conf
   would switch every `write memory` to the integrated config.
3. The diagnostics collect them. `diagnostics_problems` reads the Makefile's
   `_collect-nos-lab-diagnostics` recipe and both workflows. The recipe must
   run the lab's container logs (`$(NOS_COMPOSE) logs`), `docker exec
   nos-test-frr ps`, and `docker exec nos-test-frr cat <path>` for every log
   path the Dockerfile names, each into `$(DIAG_DIR)/<file>`, and every recipe
   line but `mkdir -p $(DIAG_DIR)` ends in `|| true`. In ci.yml's nos-dialect
   job and nightly.yml's full-stack job, a step whose run has the line
   `make _collect-nos-lab-diagnostics` carries `if: failure()` and sits after
   the step running the job's NOS tests and before the step running
   `make nos-down`, and the job's `if: failure()` upload-artifact step has a
   path pattern matching every file the recipe writes.
4. The FRR tests fail with one message. `zebra_fixture_problems` reads every
   module under tests/nos_lab/: a test is an FRR test when its file is named
   `test_frr_*.py` or its own name starts with `test_frr_`, and an SR Linux
   test when its file is `test_srl_*.py` or its name starts with `test_srl_`;
   every test must be exactly one of the two, every FRR test must ask for the
   `frr_zebra_up` fixture through `pytest.mark.usefixtures` in the module's
   `pytestmark` (one mark or a list or tuple of marks) or in its own
   decorators, and no SR Linux test may. The fixture itself
   (tests/nos_lab/conftest.py) is run through pytester, and the messages of
   `_frr_daemons.preflight_failure` are pinned with the `docker exec` faked.

Each scan is attacked below in both directions: broken edits that must be
reported and honest edits that must pass.

Limits: the scans read text and parsed YAML or AST, not a shell. A redirection
written as two words (`> /dev/null`) is refused though honest. A healthcheck part
that runs the probe through a wrapper (`sh -c "vtysh ..."`) is refused. A test
reached other than by a module-level `def test_*` (a class method, a generated
test) is not judged. Whether the image really builds is not judged; the build
itself fails on a missed sed.
"""

from __future__ import annotations

import ast
import copy
import fnmatch
import re
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.nos_lab import _frr_daemons

pytest_plugins = ["pytester"]

REPO_ROOT = Path(__file__).resolve().parents[2]
NOS_TEST_DIR = REPO_ROOT / "infra" / "nos-test"
NOS_COMPOSE_PATH = NOS_TEST_DIR / "docker-compose.yml"
FRR_DOCKERFILE_PATH = NOS_TEST_DIR / "frr" / "Dockerfile"
FRR_START_PATH = NOS_TEST_DIR / "frr" / "start.sh"
MAKEFILE_PATH = REPO_ROOT / "Makefile"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
NIGHTLY_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "nightly.yml"
NOS_LAB_DIR = REPO_ROOT / "tests" / "nos_lab"
CONFTEST_PATH = NOS_LAB_DIR / "conftest.py"

LOGGED_DAEMONS = {"zebra", "staticd"}
LOG_DIR = "/var/log/frr"
DIAG_TARGET = "_collect-nos-lab-diagnostics"
FIXTURE = "frr_zebra_up"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. The healthcheck asks zebra.
# ---------------------------------------------------------------------------

_REDIRECTION = re.compile(r"^(\d*>>?|&>)(/dev/null|&\d+)$")
_VTYSH = {"vtysh", "/usr/bin/vtysh"}


def _asks_zebra(part: str) -> bool:
    try:
        words = shlex.split(part)
    except ValueError:
        return False
    if len(words) < 3 or words[0] not in _VTYSH:
        return False
    if tuple(["vtysh", *words[1:3]]) != _frr_daemons.ZEBRA_PROBE:
        return False
    return all(_REDIRECTION.match(word) for word in words[3:])


def frr_healthcheck_problems(test) -> list[str]:
    """Why this FRR healthcheck `test` would report healthy with zebra down."""
    if not (isinstance(test, list) and len(test) == 2 and test[0] == "CMD-SHELL"):
        return [f"the FRR healthcheck is not a two-item CMD-SHELL list: {test!r}"]
    command = str(test[1])
    problems = []
    for operator in ("||", ";"):
        if operator in command:
            problems.append(f"the FRR healthcheck contains {operator!r}: {command}")
    parts = [part.strip() for part in command.split("&&")]
    if not any(_asks_zebra(part) for part in parts):
        problems.append(
            "no `&&` part of the FRR healthcheck is "
            f"`vtysh -c '{_frr_daemons.ZEBRA_PROBE[2]}'` with only redirections: {command}"
        )
    return problems


def _frr_healthcheck_test() -> list:
    return yaml.safe_load(_read(NOS_COMPOSE_PATH))["services"]["frr"]["healthcheck"]["test"]


def test_the_frr_healthcheck_asks_zebra():
    assert frr_healthcheck_problems(_frr_healthcheck_test()) == []


def test_the_healthcheck_and_the_preflight_ask_the_same_command():
    assert _frr_daemons.ZEBRA_PROBE == ("vtysh", "-c", "show ip route summary")
    command = _frr_healthcheck_test()[1]
    assert f"vtysh -c '{_frr_daemons.ZEBRA_PROBE[2]}'" in command


ZEBRA = "vtysh -c 'show ip route summary' >/dev/null 2>&1"
VERSION = "vtysh -c 'show version' >/dev/null 2>&1"
SSH = "nc -z localhost 22"


@pytest.mark.parametrize(
    "command",
    [
        f"{VERSION} && {SSH}",
        f"{ZEBRA} || true",
        f"{VERSION} && {ZEBRA} || true && {SSH}",
        f"{ZEBRA}; {SSH}",
        f"{VERSION} && vtysh -c 'show ip route' >/dev/null 2>&1 && {SSH}",
        f"{VERSION} && vtysh -c 'show ip route summary' | true && {SSH}",
        f"{VERSION} && vtysh -c 'show ip route summary' & true && {SSH}",
        f"{VERSION} && ! vtysh -c 'show ip route summary' && {SSH}",
        f"{VERSION} && vtysh -n -c 'show ip route summary' && {SSH}",
        f"{VERSION} && vtysh -c 'show ip route summary' -c 'show version' && {SSH}",
        f"{VERSION} && echo vtysh -c 'show ip route summary' && {SSH}",
        f"{VERSION} && vtysh -c 'show ip route summary >/dev/null && {SSH}",
    ],
    ids=[
        "probe-dropped",
        "probe-or-true",
        "or-anywhere",
        "semicolon",
        "other-command",
        "piped",
        "backgrounded",
        "negated",
        "no-error-flag",
        "second-command",
        "echoed",
        "unbalanced-quote",
    ],
)
def test_healthcheck_scan_refuses_a_probe_that_can_pass_with_zebra_down(command):
    assert frr_healthcheck_problems(["CMD-SHELL", command]), command


@pytest.mark.parametrize(
    "command",
    [
        f"{VERSION} && {ZEBRA} && {SSH}",
        f"{SSH} && {ZEBRA} && {VERSION}",
        f'{VERSION} && vtysh -c "show ip route summary" &>/dev/null && {SSH}',
        f"/usr/bin/vtysh -c 'show ip route summary' >/dev/null 2>&1 && {SSH}",
        "vtysh -c 'show ip route summary'",
    ],
    ids=["as-shipped", "reordered", "double-quoted", "full-path", "bare"],
)
def test_healthcheck_scan_accepts_an_honest_rewrite(command):
    assert frr_healthcheck_problems(["CMD-SHELL", command]) == []


def test_healthcheck_scan_refuses_a_non_shell_test():
    assert frr_healthcheck_problems(["CMD", "vtysh", "-c", "show ip route summary"])
    assert frr_healthcheck_problems("vtysh -c 'show ip route summary'")


# ---------------------------------------------------------------------------
# 2. zebra and staticd log to files; no frr.conf.
# ---------------------------------------------------------------------------

_LOG_GREP = re.compile(
    r"&& grep -qx '(?P<daemon>\w+)_options=\"\.\* --log file:(?P<path>\S+)\"' /etc/frr/daemons"
)


def daemon_log_paths(dockerfile: str) -> dict[str, str]:
    """daemon to log path, for every options line the Dockerfile build-checks."""
    return {m["daemon"]: m["path"] for m in _LOG_GREP.finditer(dockerfile)}


def _code_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def daemon_log_problems(dockerfile: str, start_sh: str, nos_test_files: list[str]) -> list[str]:
    """Why zebra's or staticd's own log would not be on record in the node."""
    problems = []
    code = "\n".join(_code_lines(dockerfile))
    paths = daemon_log_paths(code)
    for daemon in sorted(LOGGED_DAEMONS - set(paths)):
        problems.append(f"no `&& grep -qx` checks a --log file option on {daemon}_options")
    for daemon, path in sorted(paths.items()):
        sed = (
            f'sed -i \'s|^{daemon}_options="\\(.*\\)"$|'
            f'{daemon}_options="\\1 --log file:{path}"|\' /etc/frr/daemons'
        )
        if sed not in code:
            problems.append(f"no sed appends `--log file:{path}` to {daemon}_options")
        if not path.startswith(f"{LOG_DIR}/"):
            problems.append(f"{daemon} logs to {path}, outside {LOG_DIR}")
    if f"mkdir -p {LOG_DIR}" not in code:
        problems.append(f"the Dockerfile does not create {LOG_DIR}")
    for name, text in (("Dockerfile", code), ("start.sh", "\n".join(_code_lines(start_sh)))):
        if "frr.conf" in text:
            problems.append(f"a non-comment line of {name} names frr.conf")
    if "frr.conf" in nos_test_files:
        problems.append("infra/nos-test holds a file named frr.conf")
    return problems


def _nos_test_file_names() -> list[str]:
    return [path.name for path in NOS_TEST_DIR.rglob("*") if path.is_file()]


def _daemon_log_problems(dockerfile=None, start_sh=None, files=None) -> list[str]:
    return daemon_log_problems(
        _read(FRR_DOCKERFILE_PATH) if dockerfile is None else dockerfile,
        _read(FRR_START_PATH) if start_sh is None else start_sh,
        _nos_test_file_names() if files is None else files,
    )


def test_zebra_and_staticd_log_to_files_and_the_lab_has_no_frr_conf():
    assert _daemon_log_problems() == []
    assert daemon_log_paths(_read(FRR_DOCKERFILE_PATH)) == {
        "zebra": "/var/log/frr/zebra.log",
        "staticd": "/var/log/frr/staticd.log",
    }


def _swap(old: str, new: str):
    def edit(text: str) -> str:
        assert old in text, old
        return text.replace(old, new)

    return edit


@pytest.mark.parametrize(
    ("target", "edit"),
    [
        (
            "dockerfile",
            _swap(
                " && grep -qx 'staticd_options=\".* --log file:/var/log/frr/staticd.log\"' "
                "/etc/frr/daemons",
                "",
            ),
        ),
        ("dockerfile", _swap("s|^zebra_options=", "s|^zebra_opts=")),
        ("dockerfile", _swap(" && mkdir -p /var/log/frr", "")),
        ("dockerfile", _swap("/var/log/frr/zebra.log", "/tmp/zebra.log")),
        ("dockerfile", _swap("RUN chmod +x", "COPY frr.conf /etc/frr/frr.conf\nRUN chmod +x")),
        ("dockerfile", _swap(" && grep -qx 'zebra", " ; grep -qx 'zebra")),
        ("start_sh", _swap("/usr/sbin/sshd\n", "touch /etc/frr/frr.conf\n/usr/sbin/sshd\n")),
        ("files", lambda names: [*names, "frr.conf"]),
    ],
    ids=[
        "staticd-unchecked",
        "zebra-sed-renamed",
        "no-log-dir",
        "log-outside-dir",
        "frr-conf-copied",
        "grep-not-chained",
        "frr-conf-at-boot",
        "frr-conf-file",
    ],
)
def test_daemon_log_scan_refuses_a_lab_that_loses_a_daemon_log(target, edit):
    inputs = {
        "dockerfile": _read(FRR_DOCKERFILE_PATH),
        "start_sh": _read(FRR_START_PATH),
        "files": _nos_test_file_names(),
    }
    inputs[target] = edit(inputs[target])
    assert _daemon_log_problems(**inputs)


def test_daemon_log_scan_accepts_an_honest_rewrite():
    dockerfile = _read(FRR_DOCKERFILE_PATH)
    zebra_check = (
        " && grep -qx 'zebra_options=\".* --log file:/var/log/frr/zebra.log\"' /etc/frr/daemons"
    )
    staticd_check = (
        " && grep -qx 'staticd_options=\".* --log file:/var/log/frr/staticd.log\"' /etc/frr/daemons"
    )
    swapped = dockerfile.replace(zebra_check, "\u0000").replace(staticd_check, zebra_check)
    swapped = swapped.replace("\u0000", staticd_check)
    assert swapped != dockerfile
    commented = swapped.replace("FROM ", "# an frr.conf is deliberately absent\nFROM ", 1)
    assert _daemon_log_problems(dockerfile=commented) == []


# ---------------------------------------------------------------------------
# 3. The diagnostics collect the process list and both log files.
# ---------------------------------------------------------------------------


def _recipe(makefile: str, target: str) -> list[str]:
    lines = makefile.splitlines()
    header = re.compile(rf"^{re.escape(target)}\s*:")
    for index, line in enumerate(lines):
        if header.match(line):
            recipe = []
            for follower in lines[index + 1 :]:
                if not follower.startswith("\t"):
                    break
                recipe.append(follower.strip())
            return recipe
    return []


_OUTPUT = re.compile(r"> \$\(DIAG_DIR\)/(?P<file>[\w.*-]+) 2>&1 \|\| true$")


def _upload_patterns(job: dict) -> list[str] | None:
    for step in job.get("steps", []):
        if str(step.get("uses", "")).startswith("actions/upload-artifact") and (
            step.get("if") == "failure()"
        ):
            return str(step.get("with", {}).get("path", "")).split()
    return None


def _first_step(steps: list[dict], predicate) -> int | None:
    return next((i for i, step in enumerate(steps) if predicate(step)), None)


def _runs_line(line: str):
    return lambda step: line in [part.strip() for part in str(step.get("run", "")).splitlines()]


def _job_problems(name: str, job: dict, tests_line: str, outputs: list[str]) -> list[str]:
    steps = job.get("steps", [])
    problems = []
    collect = _first_step(steps, _runs_line(f"make {DIAG_TARGET}"))
    tests = _first_step(steps, _runs_line(tests_line))
    stop = _first_step(steps, _runs_line("make nos-down"))
    if collect is None:
        return [f"{name}: no step runs `make {DIAG_TARGET}`"]
    if steps[collect].get("if") != "failure()":
        problems.append(f"{name}: the step running `make {DIAG_TARGET}` is not `if: failure()`")
    if tests is None or not tests < collect:
        problems.append(f"{name}: `make {DIAG_TARGET}` does not run after `{tests_line}`")
    if stop is None or not collect < stop:
        problems.append(f"{name}: `make {DIAG_TARGET}` does not run before `make nos-down`")
    patterns = _upload_patterns(job)
    if patterns is None:
        problems.append(f"{name}: no `if: failure()` upload-artifact step")
        return problems
    for output in outputs:
        if not any(fnmatch.fnmatchcase(output, pattern) for pattern in patterns):
            problems.append(f"{name}: the upload does not include {output}")
    return problems


def diagnostics_problems(makefile: str, dockerfile: str, ci: str, nightly: str) -> list[str]:
    """Why a failed NOS run would not keep the FRR node's processes and daemon logs."""
    recipe = _recipe(makefile, DIAG_TARGET)
    if not recipe:
        return [f"the Makefile has no {DIAG_TARGET} recipe"]
    problems = []
    for line in recipe:
        if line != "mkdir -p $(DIAG_DIR)" and not line.endswith("|| true"):
            problems.append(f"{DIAG_TARGET}: a failure of `{line}` skips the rest")
    outputs = [m["file"] for line in recipe if (m := _OUTPUT.search(line))]
    wanted = {
        "$(NOS_COMPOSE) logs": "the lab's container logs",
        "docker exec nos-test-frr ps >": "the FRR node's process list",
    }
    for path in daemon_log_paths("\n".join(_code_lines(dockerfile))).values():
        wanted[f"docker exec nos-test-frr cat {path} >"] = path
    for start, what in wanted.items():
        if not any(line.startswith(start) and _OUTPUT.search(line) for line in recipe):
            problems.append(f"{DIAG_TARGET} does not collect {what} into $(DIAG_DIR)")
    jobs = (
        ("ci.yml nos-dialect", yaml.safe_load(ci)["jobs"]["nos-dialect"], "make nos-test-dialect"),
        (
            "nightly.yml full-stack",
            yaml.safe_load(nightly)["jobs"]["full-stack"],
            "make nos-test-feature",
        ),
    )
    for name, job, tests_line in jobs:
        problems += _job_problems(name, job, tests_line, outputs)
    return problems


def _diagnostics_inputs() -> dict[str, str]:
    return {
        "makefile": _read(MAKEFILE_PATH),
        "dockerfile": _read(FRR_DOCKERFILE_PATH),
        "ci": _read(CI_WORKFLOW_PATH),
        "nightly": _read(NIGHTLY_WORKFLOW_PATH),
    }


def test_both_workflows_collect_the_frr_processes_and_daemon_logs_on_failure():
    inputs = _diagnostics_inputs()
    assert diagnostics_problems(**inputs) == []
    outputs = [
        m["file"]
        for line in _recipe(inputs["makefile"], DIAG_TARGET)
        if (m := _OUTPUT.search(line))
    ]
    assert outputs == [
        "nos-lab-logs.txt",
        "nos-frr-ps.txt",
        "nos-frr-zebra-log.txt",
        "nos-frr-staticd-log.txt",
    ]


def _yaml_edit(mutate):
    def edit(text: str) -> str:
        data = yaml.safe_load(text)
        mutate(data["jobs"])
        return yaml.safe_dump(data, sort_keys=False)

    return edit


def _ci_steps(jobs):
    return jobs["nos-dialect"]["steps"]


def _nightly_steps(jobs):
    return jobs["full-stack"]["steps"]


def _named_step(steps, line):
    return next(step for step in steps if _runs_line(line)(step))


def _drop_ci_collect(jobs):
    _named_step(_ci_steps(jobs), f"make {DIAG_TARGET}")["run"] = "true"


def _nightly_collect_always(jobs):
    del _named_step(_nightly_steps(jobs), f"make {DIAG_TARGET}")["if"]


def _nightly_collect_after_stop(jobs):
    steps = _nightly_steps(jobs)
    step = _named_step(steps, f"make {DIAG_TARGET}")
    steps.remove(step)
    steps.append(step)


def _ci_collect_before_tests(jobs):
    steps = _ci_steps(jobs)
    step = _named_step(steps, f"make {DIAG_TARGET}")
    steps.remove(step)
    steps.insert(steps.index(_named_step(steps, "make nos-test-dialect")), step)


def _ci_upload_logs_only(jobs):
    for step in _ci_steps(jobs):
        if str(step.get("uses", "")).startswith("actions/upload-artifact"):
            step["with"]["path"] = "nos-lab-logs.txt"


def _nightly_upload_without_nos_frr(jobs):
    for step in _nightly_steps(jobs):
        if str(step.get("uses", "")).startswith("actions/upload-artifact"):
            if "nos-frr-*.txt" in str(step["with"]["path"]):
                step["with"]["path"] = step["with"]["path"].replace("nos-frr-*.txt\n", "")


@pytest.mark.parametrize(
    ("target", "edit"),
    [
        (
            "makefile",
            _swap(
                "\tdocker exec nos-test-frr cat /var/log/frr/zebra.log > "
                "$(DIAG_DIR)/nos-frr-zebra-log.txt 2>&1 || true\n",
                "",
            ),
        ),
        ("makefile", _swap("docker exec nos-test-frr ps >", "docker exec nos-test-srl ps >")),
        (
            "makefile",
            _swap("/nos-frr-staticd-log.txt 2>&1 || true", "/nos-frr-staticd-log.txt 2>&1"),
        ),
        ("makefile", _swap(f"{DIAG_TARGET}:\n", "_collect-nos-lab-logs:\n")),
        ("makefile", _swap("cat /var/log/frr/staticd.log", "cat /var/log/frr/static.log")),
        (
            "dockerfile",
            _swap(
                "/etc/frr/daemons\n\nCOPY",
                "/etc/frr/daemons \\\n && grep -qx 'bfdd_options=\".* --log "
                "file:/var/log/frr/bfdd.log\"' /etc/frr/daemons\n\nCOPY",
            ),
        ),
        ("ci", _yaml_edit(_drop_ci_collect)),
        ("ci", _yaml_edit(_ci_collect_before_tests)),
        ("ci", _yaml_edit(_ci_upload_logs_only)),
        ("nightly", _yaml_edit(_nightly_collect_always)),
        ("nightly", _yaml_edit(_nightly_collect_after_stop)),
        ("nightly", _yaml_edit(_nightly_upload_without_nos_frr)),
    ],
    ids=[
        "zebra-log-dropped",
        "ps-on-the-wrong-node",
        "failure-not-swallowed",
        "target-renamed",
        "wrong-staticd-path",
        "third-daemon-log-uncollected",
        "ci-step-dropped",
        "ci-step-before-tests",
        "ci-upload-misses-files",
        "nightly-step-always",
        "nightly-step-after-stop",
        "nightly-upload-misses-files",
    ],
)
def test_diagnostics_scan_refuses_a_run_that_loses_the_frr_record(target, edit):
    inputs = _diagnostics_inputs()
    inputs[target] = edit(inputs[target])
    assert diagnostics_problems(**inputs)


def test_diagnostics_scan_accepts_an_honest_rewrite():
    inputs = _diagnostics_inputs()
    zebra = (
        "\tdocker exec nos-test-frr cat /var/log/frr/zebra.log > "
        "$(DIAG_DIR)/nos-frr-zebra-log.txt 2>&1 || true\n"
    )
    makefile = inputs["makefile"].replace(zebra, "")
    makefile = makefile.replace(
        f"{DIAG_TARGET}:\n\tmkdir -p $(DIAG_DIR)\n",
        f"{DIAG_TARGET}:\n\tmkdir -p $(DIAG_DIR)\n{zebra.replace('zebra-log', 'zebra')}",
    )
    assert makefile != inputs["makefile"]
    inputs["makefile"] = makefile

    def rename(steps):
        _named_step(steps, f"make {DIAG_TARGET}")["name"] = "Keep the NOS lab record"

    inputs["ci"] = _yaml_edit(lambda jobs: rename(_ci_steps(jobs)))(inputs["ci"])
    inputs["nightly"] = _yaml_edit(lambda jobs: rename(_nightly_steps(jobs)))(inputs["nightly"])
    assert diagnostics_problems(**inputs) == []


# ---------------------------------------------------------------------------
# 4. The pre-flight's messages, with the `docker exec` faked.
# ---------------------------------------------------------------------------


class _FakeRun:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _done(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


SHOWN = "`docker exec nos-test-frr vtysh -c 'show ip route summary'`"


def test_preflight_asks_zebra_with_the_healthcheck_command_and_a_timeout():
    run = _FakeRun(_done(0, "Route Source  Routes  FIB\nconnected  2  2\n"))
    assert _frr_daemons.preflight_failure(reachable=lambda: True, run=run) == ""
    assert run.calls == [
        (
            ["docker", "exec", "nos-test-frr", "vtysh", "-c", "show ip route summary"],
            {"capture_output": True, "text": True, "timeout": 15},
        )
    ]


def test_preflight_names_zebra_when_vtysh_says_it_is_not_running():
    run = _FakeRun(_done(1, stderr="zebra is not running\n"))
    assert _frr_daemons.preflight_failure(reachable=lambda: True, run=run) == (
        f"lab zebra is down: {SHOWN} exited 1: zebra is not running. "
        "zebra's own log is /var/log/frr/zebra.log in the node "
        "(`make _collect-nos-lab-diagnostics` copies it); `make nos-reset` reboots the lab."
    )


def test_preflight_reads_the_not_running_line_from_stdout_as_well():
    run = _FakeRun(_done(1, stdout="% zebra is not running\n"))
    message = _frr_daemons.preflight_failure(reachable=lambda: True, run=run)
    assert message.startswith(f"lab zebra is down: {SHOWN} exited 1: % zebra is not running.")


@pytest.mark.parametrize(
    ("outcome", "tail"),
    [
        (
            _done(1, stderr="Error response from daemon: No such container: nos-test-frr\n"),
            "exited 1: Error response from daemon: No such container: nos-test-frr",
        ),
        (_done(137), "exited 137: no output"),
        (FileNotFoundError(2, "No such file or directory: 'docker'"), "raised FileNotFoundError"),
        (subprocess.TimeoutExpired(["docker"], 15), "raised TimeoutExpired"),
        (PermissionError(13, "Permission denied"), "raised PermissionError"),
    ],
    ids=["no-container", "killed-silent", "no-docker", "timeout", "no-permission"],
)
def test_preflight_does_not_claim_zebra_is_down_when_it_could_not_ask(outcome, tail):
    run = _FakeRun(outcome)
    assert _frr_daemons.preflight_failure(reachable=lambda: True, run=run) == (
        f"could not ask the lab's zebra whether it is up: {SHOWN} {tail}"
    )


def test_preflight_asks_nothing_when_the_frr_node_does_not_answer():
    run = _FakeRun(_done(1, stderr="zebra is not running\n"))
    assert _frr_daemons.preflight_failure(reachable=lambda: False, run=run) == ""
    assert run.calls == []


def test_the_reachability_probe_answers_from_a_real_socket():
    import socket

    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        assert _frr_daemons.frr_port_answers("127.0.0.1", port) is True
    assert _frr_daemons.frr_port_answers("127.0.0.1", port) is False


# ---------------------------------------------------------------------------
# 5. The session fixture, run through pytester against the real conftest.
# ---------------------------------------------------------------------------

_TWO_TESTS = (
    "import pytest\n"
    f"pytestmark = pytest.mark.usefixtures({FIXTURE!r})\n"
    "def test_one():\n"
    "    pass\n"
    "def test_two():\n"
    "    pass\n"
)


def _run_with_conftest(pytester, monkeypatch, reason: str):
    calls: list[int] = []

    def fake_preflight():
        calls.append(1)
        return reason

    monkeypatch.setattr(_frr_daemons, "preflight_failure", fake_preflight)
    pytester.makeconftest(_read(CONFTEST_PATH))
    pytester.makepyfile(test_frr_fake=_TWO_TESTS)
    result = pytester.runpytest_inprocess(
        "-p", "no:randomly", "-p", "no:cacheprovider", "-p", "no:asyncio", "-rA"
    )
    return result, calls


def test_the_fixture_fails_every_frr_test_with_the_preflight_message(pytester, monkeypatch):
    message = "lab zebra is down: fake probe exited 1: zebra is not running."
    result, calls = _run_with_conftest(pytester, monkeypatch, message)
    result.assert_outcomes(errors=2)
    assert calls == [1], "a session fixture asks zebra once per run"
    assert result.stdout.str().count(message) >= 2
    assert "Traceback" not in result.stdout.str()


def test_the_fixture_lets_the_frr_tests_run_when_zebra_answers(pytester, monkeypatch):
    result, calls = _run_with_conftest(pytester, monkeypatch, "")
    result.assert_outcomes(passed=2)
    assert calls == [1]


# ---------------------------------------------------------------------------
# 6. Every FRR test, and no SR Linux test, asks for the fixture.
# ---------------------------------------------------------------------------


def _is_fixture_mark(expr: ast.expr) -> bool:
    return (
        isinstance(expr, ast.Call)
        and ast.unparse(expr.func) == "pytest.mark.usefixtures"
        and any(isinstance(a, ast.Constant) and a.value == FIXTURE for a in expr.args)
    )


def _module_marks(tree: ast.Module) -> list[ast.expr]:
    marks: list[ast.expr] = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets
        ):
            value = node.value
            marks = list(value.elts) if isinstance(value, ast.List | ast.Tuple) else [value]
    return marks


def zebra_fixture_problems(modules: dict[str, str]) -> list[str]:
    """Why an FRR test could run without asking zebra, or an SR Linux test would."""
    problems = []
    for file_name, source in sorted(modules.items()):
        tree = ast.parse(source)
        module_wide = any(_is_fixture_mark(mark) for mark in _module_marks(tree))
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if not node.name.startswith("test_"):
                continue
            frr = file_name.startswith("test_frr_") or node.name.startswith("test_frr_")
            srl = file_name.startswith("test_srl_") or node.name.startswith("test_srl_")
            where = f"{file_name}::{node.name}"
            if frr == srl:
                problems.append(f"{where} is not exactly one of an FRR or an SR Linux test")
                continue
            uses = module_wide or any(_is_fixture_mark(d) for d in node.decorator_list)
            if frr and not uses:
                problems.append(f"{where} is an FRR test that does not use {FIXTURE}")
            if srl and uses:
                problems.append(f"{where} is an SR Linux test that uses {FIXTURE}")
    return problems


def _nos_lab_modules() -> dict[str, str]:
    return {path.name: _read(path) for path in sorted(NOS_LAB_DIR.glob("test_*.py"))}


def test_every_frr_test_and_no_srl_test_asks_whether_zebra_is_up():
    modules = _nos_lab_modules()
    assert {"test_frr_l3_driver_live.py", "test_nos_lab_live.py"} <= set(modules)
    assert zebra_fixture_problems(modules) == []


_MGMT_MARK = '    pytest.mark.usefixtures("frr_zebra_up"),\n'
_LIVE_DECORATOR = (
    '@pytest.mark.usefixtures("frr_zebra_up")\n'
    "def test_frr_add_and_remove_static_route_is_independently_verifiable():"
)
_LIVE_FRR_DEF = "def test_frr_add_and_remove_static_route_is_independently_verifiable():"
_LIVE_SRL_DEF = "def test_srl_create_vlan_binds_interface_and_is_independently_verifiable():"


@pytest.mark.parametrize(
    ("file_name", "edit"),
    [
        ("test_frr_mgmt_driver_live.py", _swap(_MGMT_MARK, "")),
        ("test_frr_mgmt_driver_live.py", _swap('"frr_zebra_up"', '"frr_zebra"')),
        (
            "test_frr_mgmt_driver_live.py",
            _swap("pytest.mark.usefixtures(", "pytest.mark.parametrize("),
        ),
        ("test_nos_lab_live.py", _swap(_LIVE_DECORATOR, _LIVE_FRR_DEF)),
        (
            "test_nos_lab_live.py",
            _swap(_LIVE_SRL_DEF, f'@pytest.mark.usefixtures("frr_zebra_up")\n{_LIVE_SRL_DEF}'),
        ),
        ("test_nos_lab_live.py", lambda s: s + "\n\ndef test_lab_boots():\n    pass\n"),
        (
            "test_srl_l2_driver_live.py",
            lambda s: s + '\n\npytestmark = pytest.mark.usefixtures("frr_zebra_up")\n',
        ),
        (
            "test_frr_l3_via_stack_live.py",
            _swap(
                'pytestmark = pytest.mark.usefixtures("frr_zebra_up")',
                "pytestmark = []",
            ),
        ),
    ],
    ids=[
        "mark-dropped",
        "other-fixture",
        "other-mark",
        "decorator-dropped",
        "srl-test-asks",
        "unclassified-test",
        "srl-module-asks",
        "via-stack-dropped",
    ],
)
def test_fixture_scan_refuses_an_frr_test_that_skips_the_question(file_name, edit):
    modules = _nos_lab_modules()
    modules[file_name] = edit(modules[file_name])
    assert zebra_fixture_problems(modules)


def test_fixture_scan_accepts_an_honest_rewrite():
    modules = _nos_lab_modules()
    via_stack = modules["test_frr_l3_via_stack_live.py"]
    via_stack = via_stack.replace(
        'pytestmark = pytest.mark.usefixtures("frr_zebra_up")',
        'pytestmark = (pytest.mark.usefixtures("frr_zebra_up"),)',
    )
    mgmt = modules["test_frr_mgmt_driver_live.py"].replace(_MGMT_MARK, "")
    mgmt = re.sub(
        r"^def (test_\w+)\(",
        r'@pytest.mark.usefixtures("frr_zebra_up")\ndef \1(',
        mgmt,
        flags=re.MULTILINE,
    )
    assert via_stack != modules["test_frr_l3_via_stack_live.py"]
    assert mgmt != modules["test_frr_mgmt_driver_live.py"]
    modules["test_frr_l3_via_stack_live.py"] = via_stack
    modules["test_frr_mgmt_driver_live.py"] = mgmt
    modules["test_frr_extra_live.py"] = (
        "import pytest\n"
        "pytestmark = [pytest.mark.skipif(False, reason='x'), "
        'pytest.mark.usefixtures("other", "frr_zebra_up")]\n'
        "def test_new():\n"
        "    pass\n"
    )
    assert zebra_fixture_problems(copy.deepcopy(modules)) == []
