"""The FRR lab node says plainly when zebra is down, and the reason is on record
(issue #1837). No lab, no Docker: parsers over the lab's files, the zebra
pre-flight with its `docker exec` faked, and the suites' own fixtures run
through pytester with a stub `docker` first on PATH.

A nightly run lost zebra one second after the FRR node booted. The node was
still reported healthy, three FRR feature tests failed on route assertions that
said nothing about zebra, and zebra's own reason was nowhere. Each part of the
fix is pinned here:

1. The healthcheck asks zebra. `frr_healthcheck_problems` reads the FRR
   service's healthcheck in infra/nos-test/docker-compose.yml. It passes only
   a two-item `CMD-SHELL` test whose command holds no newline, no `;`, no `|`
   (so no `||`), no lone `&`, no `(`, `)`, backquote, or `$(`, and is a chain
   of parts joined by `&&` in which every part is one of three known probes:
   `vtysh -c 'show version'`, `vtysh -c 'show ip route summary'` (the
   command the pre-flight below asks, `_frr_daemons.ZEBRA_PROBE`), and
   `nc -z localhost 22`, the vtysh binary as `vtysh` or `/usr/bin/vtysh`,
   quoting free, each followed by nothing but redirections to `/dev/null` or of
   one descriptor to another (`>/dev/null`, `> /dev/null`, `2>&1`,
   `&>/dev/null`). The zebra probe must be one of the parts; the others may
   come in any order or not at all.
   `test_the_docs_state_the_healthcheck_window_the_compose_file_sets` also
   pins that the compose comment, docs/NOS_LAB.md, and
   docs/TROUBLESHOOTING.md name the healthcheck's `interval` and `retries` as
   the compose file sets them, the product of the two in seconds, and
   watchfrr's 60 s restart, and that the product is longer than 60 s.
2. zebra and staticd log to files. `daemon_log_problems` reads
   infra/nos-test/frr/Dockerfile, its comment lines dropped, and requires, for
   zebra and for staticd, a `sed` that appends `--log file:<path>` to that
   daemon's options line in /etc/frr/daemons and an `&& grep -qx` of the
   result that ends its line (the line may end in the continuation
   backslash), so the build fails when the sed matched nothing; every path
   under /var/log/frr; and `mkdir -p /var/log/frr`. The RUN instructions
   holding the greps contain no `||` and no `;`, and no instruction after the
   last of them names /etc/frr/daemons. No file under infra/nos-test is named
   frr.conf and no non-comment line of the Dockerfile or start.sh names one:
   an frr.conf would switch every `write memory` to the integrated config.
3. The diagnostics collect them. `diagnostics_problems` reads the Makefile's
   `_collect-nos-lab-diagnostics` recipe and both workflows. Every recipe
   line but `mkdir -p $(DIAG_DIR)` ends in `|| true`, and the recipe holds,
   each as one whole line of a fixed shape writing to `$(DIAG_DIR)/<file>`:
   `$(NOS_COMPOSE) logs` with only `--` options; `docker exec nos-test-frr ps`
   writing its output and errors to its file, `|| echo` a line containing
   "not running" appended to that same file; one
   `docker cp nos-test-frr:<path>` for every log path the Dockerfile names;
   and `sudo -n dmesg ... 2>/dev/null | tail -200`. In ci.yml's nos-dialect
   job and nightly.yml's full-stack job, a step whose run has the line
   `make _collect-nos-lab-diagnostics` runs on failure and sits after the step
   running the job's NOS tests and before the step running `make nos-down`,
   and every file the recipe writes is matched by a path pattern (and by no
   `!` exclusion) of some upload-artifact step that runs on failure. A step
   runs on failure when its `if` is `failure()`, bare or as
   `${{ failure() }}`.
4. The pre-flight's messages are pinned with the `docker exec` faked.
5. The fixture itself (tests/nos_lab/conftest.py) is run through pytester. This and
   the runs of 7 set the inner run's own stack addresses (`_aim_inner_run`), and each
   is made as if tests/unit had been started in four environments: by hand, by make,
   with an extra stack exported, and with the ports moved.
6. The FRR tests fail with one message. `zebra_fixture_problems` reads every
   module under tests/nos_lab/. In each file named `test_*.py`, a test is an
   FRR test when its file is named `test_frr_*.py` or its own name starts with
   `test_frr_`, and an SR Linux test when its file is `test_srl_*.py` or its
   name starts with `test_srl_`; every test must be exactly one of the two,
   every FRR test must ask for the `frr_zebra_up` fixture through
   `pytest.mark.usefixtures` in the module's `pytestmark` (one mark or a list
   or tuple of marks, assigned plainly or with an annotation) or in its own
   decorators, and no SR Linux test may. The fixture's name must be a string
   literal argument of the mark, or inside a literal list or tuple unpacked
   with `*`; any other spelling (a variable, `*names`) does not count, and the
   problem says to write the name literally. No module but
   tests/nos_lab/conftest.py may define `frr_zebra_up`: no `def` of that name
   at any depth, no fixture registered with `name="frr_zebra_up"`, and no
   module-level assignment to it.
7. The VRF probes run after each suite's lab gate, and the dialect suite asks
   once. The real test_frr_l3_driver_live.py and test_frr_l3_via_stack_live.py
   are run with `--setup-only` in a pytest subprocess, the lab's port pointed
   at a closed port or at a listening socket of this test, and a stub `docker`
   first on PATH that records every call.

Each scan is attacked below in both directions: broken edits that must be
reported for their stated reason and honest edits that must pass.

Limits: the scans read text and parsed YAML or AST, not a shell. A healthcheck
part that runs a probe through a wrapper (`sh -c "vtysh ..."`), a probe with
another flag (`vtysh -u frr -c ...`), or an `exec`-form test is refused though
honest; a newline is refused even after `&&`, where the shell would continue
the chain. In the Dockerfile, a `;` inside a quoted sed script in a RUN that
holds a grep is refused though honest, a grep that opens its RUN (`RUN grep`)
is not seen as a check, and a path to /etc/frr/daemons spelled through a
variable in a later instruction, or an frr.conf named through a variable,
is not seen. A step that runs on failure
through any other condition (`always()`, `failure() || cancelled()`) is not
counted. A test reached other than by a module-level `def test_*` (a class
method, a generated test) is not judged, and an FRR test that asks for
`frr_zebra_up` as a function argument instead of through the mark is refused
though honest. Whether the image really builds is not
judged; the build itself fails on a missed sed.
"""

from __future__ import annotations

import ast
import copy
import fnmatch
import os
import re
import shlex
import socket
import subprocess
from pathlib import Path

import pytest
import yaml

from tests import _stack_aim
from tests.nos_lab import _frr_daemons
from tests.unit.test_stack_aim import EXTRA_DOTENV, MAKE_EXPORTS, MOVED, STACK_FILES, WELL_AIMED

pytest_plugins = ["pytester"]

REPO_ROOT = Path(__file__).resolve().parents[2]
NOS_TEST_DIR = REPO_ROOT / "infra" / "nos-test"
NOS_COMPOSE_PATH = NOS_TEST_DIR / "docker-compose.yml"
FRR_DOCKERFILE_PATH = NOS_TEST_DIR / "frr" / "Dockerfile"
FRR_START_PATH = NOS_TEST_DIR / "frr" / "start.sh"
MAKEFILE_PATH = REPO_ROOT / "Makefile"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
NIGHTLY_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "nightly.yml"
NOS_LAB_DOC_PATH = REPO_ROOT / "docs" / "NOS_LAB.md"
TROUBLESHOOTING_PATH = REPO_ROOT / "docs" / "TROUBLESHOOTING.md"
NOS_LAB_DIR = REPO_ROOT / "tests" / "nos_lab"
CONFTEST_PATH = NOS_LAB_DIR / "conftest.py"

LOGGED_DAEMONS = {"zebra", "staticd"}
LOG_DIR = "/var/log/frr"
DIAG_TARGET = "_collect-nos-lab-diagnostics"
FIXTURE = "frr_zebra_up"
DAEMONS_FILE = "/etc/frr/daemons"
# watchfrr restarts a dead zebra about this long after it exits (the docs'
# "about 60 s"); the healthcheck window must be longer for the docs to hold.
WATCHFRR_RESTART_SECONDS = 60


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. The healthcheck asks zebra.
# ---------------------------------------------------------------------------

_SHOW_VERSION = ("vtysh", "-c", "show version")
_SSH_PROBE = ("nc", "-z", "localhost", "22")
KNOWN_PROBES = {_SHOW_VERSION, _frr_daemons.ZEBRA_PROBE, _SSH_PROBE}
_VTYSH = {"vtysh", "/usr/bin/vtysh"}
_REDIRECTION = re.compile(r"^(\d*>>?|&>>?)(/dev/null|&\d+)$")
_REDIRECTION_OPERATOR = re.compile(r"^(\d*>>?|&>>?)$")
_REDIRECTION_START = re.compile(r"^(\d*>|&>)")
_FORBIDDEN = (
    ("\n", "a newline"),
    ("\r", "a carriage return"),
    (";", "`;`"),
    ("|", "`|` (a pipe or `||`)"),
    ("(", "`(` (a subshell)"),
    (")", "`)` (a subshell)"),
    ("`", "a backquote"),
    ("$(", "`$(`"),
)
_LONE_AMPERSAND = re.compile(r"(?<![&>])&(?![&>])")


def _probe_of(part: str) -> tuple[str, ...] | None:
    """The known probe this `&&` part runs, or None when it is anything else."""
    try:
        words = shlex.split(part)
    except ValueError:
        return None
    command: list[str] = []
    index = 0
    while index < len(words) and not _REDIRECTION_START.match(words[index]):
        command.append(words[index])
        index += 1
    while index < len(words):
        word = words[index]
        if _REDIRECTION.match(word):
            index += 1
        elif _REDIRECTION_OPERATOR.match(word) and words[index + 1 : index + 2] == ["/dev/null"]:
            index += 2
        else:
            return None
    if command and command[0] in _VTYSH:
        command[0] = "vtysh"
    probe = tuple(command)
    return probe if probe in KNOWN_PROBES else None


def frr_healthcheck_problems(test) -> list[str]:
    """Why this FRR healthcheck `test` could report healthy with zebra down."""
    if not (isinstance(test, list) and len(test) == 2 and test[0] == "CMD-SHELL"):
        return [f"the FRR healthcheck is not a two-item CMD-SHELL list: {test!r}"]
    command = str(test[1])
    problems = [
        f"the FRR healthcheck contains {what}: {command!r}"
        for token, what in _FORBIDDEN
        if token in command
    ]
    if _LONE_AMPERSAND.search(command):
        problems.append(f"the FRR healthcheck contains a lone `&`: {command!r}")
    probes = []
    for part in (part.strip() for part in command.split("&&")):
        probe = _probe_of(part)
        if probe is None:
            problems.append(
                f"`{part}` is not one of the known probes ({sorted(KNOWN_PROBES)}) "
                "followed only by redirections"
            )
        probes.append(probe)
    if _frr_daemons.ZEBRA_PROBE not in probes:
        problems.append(
            "no `&&` part of the FRR healthcheck is "
            f"`vtysh -c '{_frr_daemons.ZEBRA_PROBE[2]}'`: {command!r}"
        )
    return problems


def _frr_healthcheck() -> dict:
    return yaml.safe_load(_read(NOS_COMPOSE_PATH))["services"]["frr"]["healthcheck"]


def _frr_healthcheck_test() -> list:
    return _frr_healthcheck()["test"]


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
    ("command", "reason"),
    [
        (f"{VERSION} && {SSH}", "no `&&` part"),
        (f"{ZEBRA} || true", "`|`"),
        (f"{VERSION} && {ZEBRA} || true && {SSH}", "`|`"),
        (f"{ZEBRA}; {SSH}", "`;`"),
        (f"{VERSION} && vtysh -c 'show ip route' >/dev/null 2>&1 && {SSH}", "not one of"),
        (f"{VERSION} && vtysh -c 'show ip route summary' | true && {SSH}", "`|`"),
        (f"{VERSION} && vtysh -c 'show ip route summary' & true && {SSH}", "lone `&`"),
        (f"{VERSION} && ! vtysh -c 'show ip route summary' && {SSH}", "not one of"),
        (f"{VERSION} && vtysh -n -c 'show ip route summary' && {SSH}", "not one of"),
        (
            f"{VERSION} && vtysh -c 'show ip route summary' -c 'show version' && {SSH}",
            "not one of",
        ),
        (f"{VERSION} && echo vtysh -c 'show ip route summary' && {SSH}", "not one of"),
        (f"{VERSION} && vtysh -c 'show ip route summary >/dev/null && {SSH}", "not one of"),
        (f"{VERSION} && {ZEBRA} && {SSH} &", "lone `&`"),
        (f"{VERSION} && {ZEBRA} && {SSH}\ntrue", "a newline"),
        (f"{VERSION} && {ZEBRA} && {SSH}\nexit 0", "a newline"),
        (f"exit 0 && {VERSION} && {ZEBRA} && {SSH}", "`exit 0` is not one of"),
        (f"{VERSION} && exit 0 && {ZEBRA}", "`exit 0` is not one of"),
        (f"trap 'exit 0' EXIT && {VERSION} && {ZEBRA} && {SSH}", "`trap 'exit 0' EXIT`"),
        (f"{VERSION} && {ZEBRA} && {SSH} | cat", "`|`"),
        (f"{VERSION} && ( {ZEBRA} & ) && {SSH}", "subshell"),
        (f"{VERSION} && $(echo {ZEBRA}) && {SSH}", "`$(`"),
        (f"{VERSION} && `echo {ZEBRA}` && {SSH}", "a backquote"),
        (f"{VERSION} && vtysh -c 'show ip route summary' >/tmp/out && {SSH}", "not one of"),
        (f"{VERSION} && {ZEBRA} && {SSH} && true", "`true` is not one of"),
        (f"{VERSION} && && {ZEBRA}", "`` is not one of"),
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
        "trailing-background",
        "newline-true",
        "newline-exit-0",
        "exit-0-first",
        "exit-0-in-the-middle",
        "trap-exit-0",
        "last-part-piped",
        "subshell-backgrounds-the-probe",
        "command-substitution",
        "backquotes",
        "redirect-to-a-file",
        "extra-true-part",
        "empty-part",
    ],
)
def test_healthcheck_scan_refuses_a_probe_that_can_pass_with_zebra_down(command, reason):
    problems = frr_healthcheck_problems(["CMD-SHELL", command])
    assert any(reason in problem for problem in problems), problems


@pytest.mark.parametrize(
    "command",
    [
        f"{VERSION} && {ZEBRA} && {SSH}",
        f"{SSH} && {ZEBRA} && {VERSION}",
        f"{ZEBRA} && {SSH} && {VERSION}",
        f'{VERSION} && vtysh -c "show ip route summary" &>/dev/null && {SSH}',
        f"/usr/bin/vtysh -c 'show ip route summary' >/dev/null 2>&1 && {SSH}",
        f"{VERSION} && vtysh -c 'show ip route summary' > /dev/null 2>&1 && {SSH}",
        f"{VERSION} && vtysh -c 'show ip route summary' 1>/dev/null 2>/dev/null && {SSH}",
        f"{VERSION}  &&  {ZEBRA}  &&  {SSH}",
        f"vtysh -c 'show version' && {ZEBRA} && nc -z localhost 22 >/dev/null 2>&1",
        "vtysh -c 'show ip route summary'",
    ],
    ids=[
        "as-shipped",
        "reordered",
        "zebra-first",
        "double-quoted-and-ampersand-redirect",
        "full-path",
        "two-word-redirect",
        "split-redirects",
        "extra-spaces",
        "redirections-moved",
        "bare",
    ],
)
def test_healthcheck_scan_accepts_an_honest_rewrite(command):
    assert frr_healthcheck_problems(["CMD-SHELL", command]) == []


def test_healthcheck_scan_refuses_a_non_shell_test():
    assert frr_healthcheck_problems(["CMD", "vtysh", "-c", "show ip route summary"])
    assert frr_healthcheck_problems(["CMD", "sh", "-c", f"{VERSION} && {ZEBRA} && {SSH}"])
    assert frr_healthcheck_problems("vtysh -c 'show ip route summary'")


def _seconds(duration: str) -> int:
    match = re.fullmatch(r"(\d+)s", duration)
    assert match, f"the FRR healthcheck interval is not whole seconds: {duration!r}"
    return int(match[1])


def _compose_healthcheck_comment() -> str:
    lines = _read(NOS_COMPOSE_PATH).splitlines()
    start = lines.index("    healthcheck:", next(i for i, s in enumerate(lines) if s == "  frr:"))
    comment = []
    for line in lines[start + 1 :]:
        if not line.strip().startswith("#"):
            break
        comment.append(line.strip().lstrip("#").strip())
    return " ".join(comment)


def _doc_section(path: Path, heading: str) -> str:
    text = _read(path)
    start = text.index(heading)
    following = re.compile(r"^#+ ", re.MULTILINE).search(text, start + len(heading))
    end = following.start() if following else len(text)
    return " ".join(text[start:end].split())


def test_the_docs_state_the_healthcheck_window_the_compose_file_sets():
    """A zebra that watchfrr restarts within the window never shows as
    unhealthy; the docs say so with the compose file's numbers, so a change to
    `interval` or `retries` fails here until they are restated."""
    healthcheck = _frr_healthcheck()
    interval = str(healthcheck["interval"])
    retries = int(healthcheck["retries"])
    window = _seconds(interval) * retries
    assert window > WATCHFRR_RESTART_SECONDS
    texts = {
        "the compose comment": _compose_healthcheck_comment(),
        "docs/NOS_LAB.md": _doc_section(NOS_LAB_DOC_PATH, "## The FRR node's health"),
        "docs/TROUBLESHOOTING.md": _doc_section(
            TROUBLESHOOTING_PATH, "### NOS lab: every FRR test fails at setup"
        ),
    }
    for name, text in texts.items():
        for fact in (f"`interval: {interval}`", f"`retries: {retries}`", f"{window} s"):
            assert fact in text, f"{name} does not state {fact}"
        assert f"{WATCHFRR_RESTART_SECONDS} s" in text, name


# ---------------------------------------------------------------------------
# 2. zebra and staticd log to files; no frr.conf.
# ---------------------------------------------------------------------------

_LOG_GREP = re.compile(
    r"&& grep -qx '(?P<daemon>\w+)_options=\"\.\* --log file:(?P<path>\S+)\"' "
    + re.escape(DAEMONS_FILE)
    + r"[ \t]*\\?[ \t]*$",
    re.MULTILINE,
)


def _code_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def daemon_log_paths(dockerfile: str) -> dict[str, str]:
    """daemon to log path, for every options line the Dockerfile build-checks."""
    code = "\n".join(_code_lines(dockerfile))
    return {m["daemon"]: m["path"] for m in _LOG_GREP.finditer(code)}


def _instructions(dockerfile: str) -> list[str]:
    """The Dockerfile's instructions, comment and blank lines dropped and
    continuation lines joined, the way the builder reads them."""
    instructions: list[str] = []
    current: list[str] = []
    for line in dockerfile.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            current.append(stripped[:-1].strip())
            continue
        current.append(stripped)
        instructions.append(" ".join(current))
        current = []
    if current:
        instructions.append(" ".join(current))
    return instructions


def daemon_log_problems(dockerfile: str, start_sh: str, nos_test_files: list[str]) -> list[str]:
    """Why zebra's or staticd's own log would not be on record in the node."""
    problems = []
    code = "\n".join(_code_lines(dockerfile))
    paths = daemon_log_paths(dockerfile)
    for daemon in sorted(LOGGED_DAEMONS - set(paths)):
        problems.append(
            f"no `&& grep -qx` that ends its line checks a --log file option on {daemon}_options"
        )
    for daemon, path in sorted(paths.items()):
        sed = (
            f'sed -i \'s|^{daemon}_options="\\(.*\\)"$|'
            f'{daemon}_options="\\1 --log file:{path}"|\' {DAEMONS_FILE}'
        )
        if sed not in code:
            problems.append(f"no sed appends `--log file:{path}` to {daemon}_options")
        if not path.startswith(f"{LOG_DIR}/"):
            problems.append(f"{daemon} logs to {path}, outside {LOG_DIR}")
    instructions = _instructions(dockerfile)
    checking = [
        index
        for index, instruction in enumerate(instructions)
        if any(f"grep -qx '{daemon}_options=" in instruction for daemon in paths)
    ]
    for index in checking:
        for operator in ("||", ";"):
            if operator in instructions[index]:
                problems.append(f"the RUN that checks a daemon's options contains {operator!r}")
    if checking:
        for later in instructions[max(checking) + 1 :]:
            if DAEMONS_FILE in later:
                problems.append(f"an instruction after the checks names {DAEMONS_FILE}: {later}")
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
    """An edit that replaces `old`. It never raises: an edit that no longer
    applies leaves the text as it is, and the case then fails on the scan's
    verdict, which must name the case's reason."""
    return lambda text: text.replace(old, new)


def _after_grep(daemon: str, added: str):
    """An edit that puts `added` right after `daemon`'s build-check grep, found
    the way the scan finds it."""

    def edit(text: str) -> str:
        pattern = re.compile(
            rf"(&& grep -qx '{daemon}_options=[^\n]*{re.escape(DAEMONS_FILE)})", re.MULTILINE
        )
        return pattern.sub(lambda m: m[1] + added, text, count=1)

    return edit


_STATICD_GREP = (
    " && grep -qx 'staticd_options=\".* --log file:/var/log/frr/staticd.log\"' /etc/frr/daemons"
)
_ZEBRA_GREP = (
    " && grep -qx 'zebra_options=\".* --log file:/var/log/frr/zebra.log\"' /etc/frr/daemons"
)


@pytest.mark.parametrize(
    ("target", "edit", "reason"),
    [
        ("dockerfile", _swap(_STATICD_GREP, ""), "checks a --log file option on staticd_options"),
        (
            "dockerfile",
            _swap("s|^zebra_options=", "s|^zebra_opts="),
            "no sed appends `--log file:/var/log/frr/zebra.log` to zebra_options",
        ),
        ("dockerfile", _swap(" && mkdir -p /var/log/frr", ""), "does not create /var/log/frr"),
        ("dockerfile", _swap("/var/log/frr/zebra.log", "/tmp/zebra.log"), "outside /var/log/frr"),
        (
            "dockerfile",
            _swap("RUN chmod +x", "COPY frr.conf /etc/frr/frr.conf\nRUN chmod +x"),
            "Dockerfile names frr.conf",
        ),
        (
            "dockerfile",
            _swap(" && grep -qx 'zebra", " ; grep -qx 'zebra"),
            "checks a --log file option on zebra_options",
        ),
        (
            "dockerfile",
            _after_grep("staticd", " || true"),
            "checks a --log file option on staticd_options",
        ),
        ("dockerfile", _after_grep("staticd", " \\\n || true"), "contains '||'"),
        ("dockerfile", _swap(" && mkdir -p /var/log/frr", " ; mkdir -p /var/log/frr"), "';'"),
        (
            "dockerfile",
            _after_grep("staticd", "\n\nRUN sed -i 's/ --log file:[^\"]*//' /etc/frr/daemons"),
            "an instruction after the checks names /etc/frr/daemons",
        ),
        (
            "dockerfile",
            lambda text: text + "COPY daemons /etc/frr/daemons\n",
            "an instruction after the checks names /etc/frr/daemons",
        ),
        (
            "start_sh",
            _swap("/usr/sbin/sshd\n", "touch /etc/frr/frr.conf\n/usr/sbin/sshd\n"),
            "start.sh names frr.conf",
        ),
        ("files", lambda names: [*names, "frr.conf"], "holds a file named frr.conf"),
    ],
    ids=[
        "staticd-unchecked",
        "zebra-sed-renamed",
        "no-log-dir",
        "log-outside-dir",
        "frr-conf-copied",
        "grep-not-chained",
        "grep-or-true",
        "or-true-on-the-next-line",
        "semicolon-in-the-run",
        "later-run-strips-the-options",
        "later-copy-replaces-the-file",
        "frr-conf-at-boot",
        "frr-conf-file",
    ],
)
def test_daemon_log_scan_refuses_a_lab_that_loses_a_daemon_log(target, edit, reason):
    inputs = {
        "dockerfile": _read(FRR_DOCKERFILE_PATH),
        "start_sh": _read(FRR_START_PATH),
        "files": _nos_test_file_names(),
    }
    inputs[target] = edit(inputs[target])
    problems = _daemon_log_problems(**inputs)
    assert any(reason in problem for problem in problems), problems


def test_daemon_log_scan_accepts_an_honest_rewrite():
    dockerfile = _read(FRR_DOCKERFILE_PATH)
    swapped = dockerfile.replace(_ZEBRA_GREP, "\u0000").replace(_STATICD_GREP, _ZEBRA_GREP)
    swapped = swapped.replace("\u0000", _STATICD_GREP)
    assert swapped != dockerfile
    commented = swapped.replace("FROM ", "# an frr.conf is deliberately absent\nFROM ", 1)
    continued = _after_grep("zebra", "   \\\n && echo checked")(commented)
    assert continued != commented
    later_comment = continued.replace(
        "COPY start.sh", "# /etc/frr/daemons is final above\nCOPY start.sh", 1
    )
    assert later_comment != continued
    assert _daemon_log_problems(dockerfile=later_comment) == []


# ---------------------------------------------------------------------------
# 3. The diagnostics collect the processes, both log files, and the kernel log.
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


_FILE = r"\$\(DIAG_DIR\)/(?P<file>[\w.-]+)"
_COLLECTORS = {
    "the lab's container logs": re.compile(
        rf"^\$\(NOS_COMPOSE\) logs(?: --[\w-]+(?:[ =][\w-]+)?)* > {_FILE} 2>&1 \|\| true$"
    ),
    "the FRR node's process list": re.compile(
        rf"^docker exec nos-test-frr ps > {_FILE} 2>&1 "
        r'\|\| echo "[^"$`\\]*not running[^"$`\\]*" >> \$\(DIAG_DIR\)/(?P=file) \|\| true$'
    ),
    "the host's kernel log": re.compile(
        rf"^sudo -n dmesg(?: -[A-Za-z]+)* 2>/dev/null \| tail -200 > {_FILE} \|\| true$"
    ),
}


def _daemon_log_collector(path: str) -> re.Pattern:
    return re.compile(rf"^docker cp nos-test-frr:{re.escape(path)} {_FILE} \|\| true$")


def _runs_on_failure(step: dict) -> bool:
    condition = str(step.get("if", "")).strip()
    expression = re.fullmatch(r"\$\{\{\s*(.*?)\s*\}\}", condition)
    return (expression[1] if expression else condition) == "failure()"


def _upload_patterns(job: dict) -> list[str] | None:
    """Every path pattern of every upload-artifact step that runs on failure."""
    patterns: list[str] | None = None
    for step in job.get("steps", []):
        if str(step.get("uses", "")).startswith("actions/upload-artifact") and _runs_on_failure(
            step
        ):
            patterns = (patterns or []) + str(step.get("with", {}).get("path", "")).split()
    return patterns


def _uploaded(output: str, patterns: list[str]) -> bool:
    included = any(fnmatch.fnmatchcase(output, p) for p in patterns if not p.startswith("!"))
    excluded = any(fnmatch.fnmatchcase(output, p[1:]) for p in patterns if p.startswith("!"))
    return included and not excluded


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
    if not _runs_on_failure(steps[collect]):
        problems.append(f"{name}: the step running `make {DIAG_TARGET}` does not run on failure")
    if tests is None or not tests < collect:
        problems.append(f"{name}: `make {DIAG_TARGET}` does not run after `{tests_line}`")
    if stop is None or not collect < stop:
        problems.append(f"{name}: `make {DIAG_TARGET}` does not run before `make nos-down`")
    patterns = _upload_patterns(job)
    if patterns is None:
        problems.append(f"{name}: no upload-artifact step runs on failure")
        return problems
    for output in outputs:
        if not _uploaded(output, patterns):
            problems.append(f"{name}: the upload does not include {output}")
    return problems


def diagnostics_outputs(makefile: str, dockerfile: str) -> list[str]:
    """The files the recipe's recognized collectors write, in recipe order."""
    shapes = list(_COLLECTORS.values()) + [
        _daemon_log_collector(path) for path in daemon_log_paths(dockerfile).values()
    ]
    return [
        m["file"]
        for line in _recipe(makefile, DIAG_TARGET)
        for shape in shapes
        if (m := shape.match(line))
    ]


def diagnostics_problems(makefile: str, dockerfile: str, ci: str, nightly: str) -> list[str]:
    """Why a failed NOS run would not keep the FRR node's processes, its daemon
    logs, and the host's kernel log."""
    recipe = _recipe(makefile, DIAG_TARGET)
    if not recipe:
        return [f"the Makefile has no {DIAG_TARGET} recipe"]
    problems = []
    for line in recipe:
        if line != "mkdir -p $(DIAG_DIR)" and not line.endswith("|| true"):
            problems.append(f"{DIAG_TARGET}: a failure of `{line}` skips the rest")
    wanted = dict(_COLLECTORS)
    for path in daemon_log_paths(dockerfile).values():
        wanted[path] = _daemon_log_collector(path)
    for what, shape in wanted.items():
        if not any(shape.match(line) for line in recipe):
            problems.append(f"{DIAG_TARGET} does not collect {what} into $(DIAG_DIR)")
    outputs = diagnostics_outputs(makefile, dockerfile)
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


def test_both_workflows_collect_the_frr_record_on_failure():
    inputs = _diagnostics_inputs()
    assert diagnostics_problems(**inputs) == []
    assert diagnostics_outputs(inputs["makefile"], inputs["dockerfile"]) == [
        "nos-lab-logs.txt",
        "nos-frr-ps.txt",
        "nos-frr-zebra-log.txt",
        "nos-frr-staticd-log.txt",
        "nos-host-kernel.txt",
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


def _uploads(steps):
    return [s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact")]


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
    for step in _uploads(_ci_steps(jobs)):
        step["with"]["path"] = "nos-lab-logs.txt"


def _ci_upload_without_kernel_log(jobs):
    for step in _uploads(_ci_steps(jobs)):
        step["with"]["path"] = step["with"]["path"].replace("nos-host-kernel.txt\n", "")


def _ci_upload_excludes_the_process_list(jobs):
    for step in _uploads(_ci_steps(jobs)):
        step["with"]["path"] += "!nos-frr-ps.txt\n"


def _ci_upload_always(jobs):
    for step in _uploads(_ci_steps(jobs)):
        step["if"] = "success()"


def _nightly_upload_without_nos_frr(jobs):
    for step in _uploads(_nightly_steps(jobs)):
        step["with"]["path"] = step["with"]["path"].replace("nos-frr-*.txt\n", "")


_PS_LINE = (
    "\tdocker exec nos-test-frr ps > $(DIAG_DIR)/nos-frr-ps.txt 2>&1 || echo "
    '"docker exec nos-test-frr ps failed: the node was not running, or docker could not reach it"'
    " >> $(DIAG_DIR)/nos-frr-ps.txt || true\n"
)
_ZEBRA_CP = (
    "\tdocker cp nos-test-frr:/var/log/frr/zebra.log $(DIAG_DIR)/nos-frr-zebra-log.txt || true\n"
)
_KERNEL = "\tsudo -n dmesg -T 2>/dev/null | tail -200 > $(DIAG_DIR)/nos-host-kernel.txt || true\n"


@pytest.mark.parametrize(
    ("target", "edit", "reason"),
    [
        ("makefile", _swap(_ZEBRA_CP, ""), "does not collect /var/log/frr/zebra.log"),
        (
            "makefile",
            _swap(
                _ZEBRA_CP,
                "\tdocker exec nos-test-frr cat /var/log/frr/zebra.log > "
                "$(DIAG_DIR)/nos-frr-zebra-log.txt 2>&1 || true\n",
            ),
            "does not collect /var/log/frr/zebra.log",
        ),
        (
            "makefile",
            _swap("docker exec nos-test-frr ps >", "docker exec nos-test-srl ps >"),
            "does not collect the FRR node's process list",
        ),
        (
            "makefile",
            _swap(
                "docker exec nos-test-frr ps > $(DIAG_DIR)/nos-frr-ps.txt 2>&1 ||",
                "docker exec nos-test-frr ps > /dev/null; "
                "true > $(DIAG_DIR)/nos-frr-ps.txt 2>&1 ||",
            ),
            "does not collect the FRR node's process list",
        ),
        (
            "makefile",
            _swap(
                _PS_LINE,
                "\tdocker exec nos-test-frr ps > $(DIAG_DIR)/nos-frr-ps.txt 2>&1 || true\n",
            ),
            "does not collect the FRR node's process list",
        ),
        (
            "makefile",
            _swap(">> $(DIAG_DIR)/nos-frr-ps.txt", ">> $(DIAG_DIR)/nos-frr-ps-note.txt"),
            "does not collect the FRR node's process list",
        ),
        (
            "makefile",
            _swap("/nos-frr-staticd-log.txt || true", "/nos-frr-staticd-log.txt"),
            "skips the rest",
        ),
        ("makefile", _swap(f"{DIAG_TARGET}:\n", "_collect-nos-lab-logs:\n"), "has no"),
        (
            "makefile",
            _swap("nos-test-frr:/var/log/frr/staticd.log", "nos-test-frr:/var/log/frr/static.log"),
            "does not collect /var/log/frr/staticd.log",
        ),
        ("makefile", _swap(_KERNEL, ""), "does not collect the host's kernel log"),
        (
            "makefile",
            _swap("sudo -n dmesg", "sudo dmesg"),
            "does not collect the host's kernel log",
        ),
        (
            "dockerfile",
            _after_grep(
                "staticd",
                " \\\n && grep -qx 'bfdd_options=\".* --log file:/var/log/frr/bfdd.log\"' "
                "/etc/frr/daemons",
            ),
            "does not collect /var/log/frr/bfdd.log",
        ),
        ("ci", _yaml_edit(_drop_ci_collect), "no step runs"),
        ("ci", _yaml_edit(_ci_collect_before_tests), "does not run after"),
        ("ci", _yaml_edit(_ci_upload_logs_only), "the upload does not include nos-frr-ps.txt"),
        (
            "ci",
            _yaml_edit(_ci_upload_without_kernel_log),
            "the upload does not include nos-host-kernel.txt",
        ),
        (
            "ci",
            _yaml_edit(_ci_upload_excludes_the_process_list),
            "the upload does not include nos-frr-ps.txt",
        ),
        ("ci", _yaml_edit(_ci_upload_always), "no upload-artifact step runs on failure"),
        ("nightly", _yaml_edit(_nightly_collect_always), "does not run on failure"),
        ("nightly", _yaml_edit(_nightly_collect_after_stop), "does not run before"),
        (
            "nightly",
            _yaml_edit(_nightly_upload_without_nos_frr),
            "the upload does not include nos-frr-zebra-log.txt",
        ),
    ],
    ids=[
        "zebra-log-dropped",
        "daemon-log-read-with-exec",
        "ps-on-the-wrong-node",
        "ps-output-discarded",
        "ps-failure-leaves-no-line",
        "ps-note-in-another-file",
        "failure-not-swallowed",
        "target-renamed",
        "wrong-staticd-path",
        "kernel-log-dropped",
        "sudo-may-prompt",
        "third-daemon-log-uncollected",
        "ci-step-dropped",
        "ci-step-before-tests",
        "ci-upload-misses-files",
        "ci-upload-misses-the-kernel-log",
        "ci-upload-excludes-a-file",
        "ci-upload-not-on-failure",
        "nightly-step-always",
        "nightly-step-after-stop",
        "nightly-upload-misses-files",
    ],
)
def test_diagnostics_scan_refuses_a_run_that_loses_the_frr_record(target, edit, reason):
    inputs = _diagnostics_inputs()
    inputs[target] = edit(inputs[target])
    problems = diagnostics_problems(**inputs)
    assert any(reason in problem for problem in problems), problems


def test_diagnostics_scan_accepts_an_honest_rewrite():
    inputs = _diagnostics_inputs()
    makefile = inputs["makefile"].replace(_ZEBRA_CP, "")
    makefile = makefile.replace(
        f"{DIAG_TARGET}:\n\tmkdir -p $(DIAG_DIR)\n",
        f"{DIAG_TARGET}:\n\tmkdir -p $(DIAG_DIR)\n{_ZEBRA_CP.replace('zebra-log', 'zebra')}",
    )
    makefile = makefile.replace(
        "failed: the node was not running, or docker could not reach it",
        "failed, so nos-test-frr is not running",
    )
    makefile = makefile.replace("logs --tail 400 >", "logs --no-color --tail=400 >")
    assert makefile.count("nos-frr-zebra.txt") == 1
    assert "so nos-test-frr is not running" in makefile
    assert "--tail=400" in makefile
    inputs["makefile"] = makefile

    def rename_and_respell(steps):
        collect = _named_step(steps, f"make {DIAG_TARGET}")
        collect["name"] = "Keep the NOS lab record"
        collect["if"] = "${{ failure() }}"
        for upload in _uploads(steps):
            upload["if"] = "${{failure()}}"

    def earlier_upload(steps):
        upload = _uploads(steps)[0]
        steps.insert(
            steps.index(upload),
            {
                "name": "Upload screenshots",
                "if": "failure()",
                "uses": upload["uses"],
                "with": {"name": "shots", "path": "shots/**"},
            },
        )

    def split_upload(steps):
        upload = _uploads(steps)[0]
        paths = upload["with"]["path"].split()
        upload["with"]["path"] = "\n".join(p for p in paths if p != "nos-host-kernel.txt")
        steps.insert(
            steps.index(upload) + 1,
            {
                "name": "Upload the kernel log",
                "if": "failure()",
                "uses": upload["uses"],
                "with": {"name": "kernel", "path": "nos-host-kernel.txt"},
            },
        )

    def ci(jobs):
        rename_and_respell(_ci_steps(jobs))
        split_upload(_ci_steps(jobs))

    def nightly(jobs):
        earlier_upload(_nightly_steps(jobs))
        rename_and_respell(_nightly_steps(jobs))

    inputs["ci"] = _yaml_edit(ci)(inputs["ci"])
    inputs["nightly"] = _yaml_edit(nightly)(inputs["nightly"])
    assert "Upload the kernel log" in inputs["ci"]
    assert "Upload screenshots" in inputs["nightly"]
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


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


SURROUNDINGS = {
    "by hand": {},
    "by make": MAKE_EXPORTS,
    "an extra stack exported": {**WELL_AIMED, "COMPOSE_FILE": STACK_FILES},
    "ports moved": MOVED,
}


@pytest.fixture(params=SURROUNDINGS.values(), ids=SURROUNDINGS)
def surroundings(request, monkeypatch):
    """The stack variables tests/unit itself was started with, each set in turn, so that
    a run by hand meets what `make test-root` (CI's backend-guards job) exports."""
    for name in (*_stack_aim.ADDRESSES, *_stack_aim.COMPOSE_VARIABLES):
        monkeypatch.delenv(name, raising=False)
    for name, value in request.param.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(_stack_aim, "EXPORTED", frozenset(os.environ))


def _aim_inner_run(monkeypatch) -> None:
    """Aim an inner run of tests/nos_lab at a closed port and at nothing else.

    What this process inherited aims its own caller at a stack, and make exports four
    addresses to every recipe. An inner run given the closed port on top of those names
    two places, which tests/_stack_aim.py refuses. So the other addresses are unset here,
    and the compose and port variables blank, which hides a `.env`'s as well."""
    for name in _stack_aim.ADDRESSES:
        monkeypatch.delenv(name, raising=False)
    for name in _stack_aim.COMPOSE_VARIABLES:
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("HERD_BASE_URL", f"https://127.0.0.1:{_closed_port()}/api")
    # An in-process run asks this process's copy of the guard what was exported.
    monkeypatch.setattr(_stack_aim, "EXPORTED", frozenset(os.environ))


def _run_with_conftest(pytester, monkeypatch, reason: str):
    calls: list[int] = []

    def fake_preflight():
        calls.append(1)
        return reason

    monkeypatch.setattr(_frr_daemons, "preflight_failure", fake_preflight)
    _aim_inner_run(monkeypatch)
    pytester.makeconftest(_read(CONFTEST_PATH))
    pytester.makepyfile(test_frr_fake=_TWO_TESTS)
    result = pytester.runpytest_inprocess(
        "-p", "no:randomly", "-p", "no:cacheprovider", "-p", "no:asyncio", "-rA"
    )
    return result, calls


def test_the_fixture_fails_every_frr_test_with_the_preflight_message(
    surroundings, pytester, monkeypatch
):
    message = "lab zebra is down: fake probe exited 1: zebra is not running."
    result, calls = _run_with_conftest(pytester, monkeypatch, message)
    result.assert_outcomes(errors=2)
    assert calls == [1], "a session fixture asks zebra once per run"
    assert result.stdout.str().count(message) >= 2
    assert "Traceback" not in result.stdout.str()
    assert "pytest.fail(" not in result.stdout.str(), "the failure shows no fixture source"


def test_the_fixture_lets_the_frr_tests_run_when_zebra_answers(surroundings, pytester, monkeypatch):
    result, calls = _run_with_conftest(pytester, monkeypatch, "")
    result.assert_outcomes(passed=2)
    assert calls == [1]


def test_an_in_process_inner_run_is_aimed_beside_a_dotenv_for_an_extra_stack(pytester, monkeypatch):
    lines = [f"{name}={value}\n" for name, value in EXTRA_DOTENV.items()]
    (pytester.path / ".env").write_text("".join(lines), encoding="utf-8")
    monkeypatch.setattr(_stack_aim, "REPO_ROOT", pytester.path)
    result, _ = _run_with_conftest(pytester, monkeypatch, "")
    result.assert_outcomes(passed=2)


# ---------------------------------------------------------------------------
# 6. Every FRR test, and no SR Linux test, asks for the fixture; only the
#    conftest defines it.
# ---------------------------------------------------------------------------


def _literal_names(args: list[ast.expr]) -> list[str]:
    names = []
    for arg in args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            names.append(arg.value)
        elif isinstance(arg, ast.Starred) and isinstance(arg.value, ast.List | ast.Tuple):
            names += [
                e.value
                for e in arg.value.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            ]
    return names


def _is_fixture_mark(expr: ast.expr) -> bool:
    return (
        isinstance(expr, ast.Call)
        and ast.unparse(expr.func) == "pytest.mark.usefixtures"
        and FIXTURE in _literal_names(expr.args)
    )


def _module_marks(tree: ast.Module) -> list[ast.expr]:
    marks: list[ast.expr] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
            value = node.value
            marks = list(value.elts) if isinstance(value, ast.List | ast.Tuple) else [value]
    return marks


def _fixture_definitions(tree: ast.Module) -> list[int]:
    """Lines that define a fixture or a name `frr_zebra_up` in this module."""
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == FIXTURE:
            lines.append(node.lineno)
        elif isinstance(node, ast.Call) and any(
            k.arg == "name" and isinstance(k.value, ast.Constant) and k.value.value == FIXTURE
            for k in node.keywords
        ):
            lines.append(node.lineno)
    for node in tree.body:
        targets = (
            node.targets
            if isinstance(node, ast.Assign)
            else [node.target]
            if isinstance(node, ast.AnnAssign)
            else []
        )
        if any(isinstance(t, ast.Name) and t.id == FIXTURE for t in targets):
            lines.append(node.lineno)
    return sorted(lines)


def zebra_fixture_problems(modules: dict[str, str]) -> list[str]:
    """Why an FRR test could run without asking zebra, or an SR Linux test
    would. `modules` maps each path under tests/nos_lab/ to its source."""
    problems = []
    for path, source in sorted(modules.items()):
        tree = ast.parse(source)
        if path != "conftest.py":
            for line in _fixture_definitions(tree):
                problems.append(
                    f"{path}:{line} defines {FIXTURE}, which only tests/nos_lab/conftest.py may"
                )
        file_name = path.rsplit("/", 1)[-1]
        if not file_name.startswith("test_"):
            continue
        module_wide = any(_is_fixture_mark(mark) for mark in _module_marks(tree))
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if not node.name.startswith("test_"):
                continue
            frr = file_name.startswith("test_frr_") or node.name.startswith("test_frr_")
            srl = file_name.startswith("test_srl_") or node.name.startswith("test_srl_")
            where = f"{path}::{node.name}"
            if frr == srl:
                problems.append(f"{where} is not exactly one of an FRR or an SR Linux test")
                continue
            uses = module_wide or any(_is_fixture_mark(d) for d in node.decorator_list)
            if frr and not uses:
                problems.append(
                    f"{where} is an FRR test that does not use {FIXTURE} (name it as a "
                    "string literal in pytest.mark.usefixtures, in pytestmark or on the test)"
                )
            if srl and uses:
                problems.append(f"{where} is an SR Linux test that uses {FIXTURE}")
    return problems


def _nos_lab_modules() -> dict[str, str]:
    return {
        path.relative_to(NOS_LAB_DIR).as_posix(): _read(path)
        for path in sorted(NOS_LAB_DIR.rglob("*.py"))
    }


def test_every_frr_test_and_no_srl_test_asks_whether_zebra_is_up():
    modules = _nos_lab_modules()
    assert {
        "conftest.py",
        "_frr_daemons.py",
        "test_frr_l3_driver_live.py",
        "test_nos_lab_live.py",
    } <= set(modules)
    assert zebra_fixture_problems(modules) == []


_MGMT_MARK = '    pytest.mark.usefixtures("frr_zebra_up"),\n'
_LIVE_DECORATOR = (
    '@pytest.mark.usefixtures("frr_zebra_up")\n'
    "def test_frr_add_and_remove_static_route_is_independently_verifiable():"
)
_LIVE_FRR_DEF = "def test_frr_add_and_remove_static_route_is_independently_verifiable():"
_LIVE_SRL_DEF = "def test_srl_create_vlan_binds_interface_and_is_independently_verifiable():"
_NO_OP_FIXTURE = "@pytest.fixture\ndef frr_zebra_up():\n    return None\n\n\n"


@pytest.mark.parametrize(
    ("file_name", "edit", "reason"),
    [
        ("test_frr_mgmt_driver_live.py", _swap(_MGMT_MARK, ""), "does not use frr_zebra_up"),
        (
            "test_frr_mgmt_driver_live.py",
            _swap('"frr_zebra_up"', '"frr_zebra"'),
            "does not use frr_zebra_up",
        ),
        (
            "test_frr_mgmt_driver_live.py",
            _swap("pytest.mark.usefixtures(", "pytest.mark.parametrize("),
            "does not use frr_zebra_up",
        ),
        (
            "test_frr_mgmt_driver_live.py",
            _swap('pytest.mark.usefixtures("frr_zebra_up")', "pytest.mark.usefixtures(*NAMES)"),
            "name it as a string literal",
        ),
        (
            "test_nos_lab_live.py",
            _swap(_LIVE_DECORATOR, _LIVE_FRR_DEF),
            "does not use frr_zebra_up",
        ),
        (
            "test_nos_lab_live.py",
            _swap(_LIVE_SRL_DEF, f'@pytest.mark.usefixtures("frr_zebra_up")\n{_LIVE_SRL_DEF}'),
            "is an SR Linux test that uses frr_zebra_up",
        ),
        (
            "test_nos_lab_live.py",
            lambda s: s + "\n\ndef test_lab_boots():\n    pass\n",
            "test_lab_boots is not exactly one",
        ),
        (
            "test_srl_l2_driver_live.py",
            lambda s: s + '\n\npytestmark = pytest.mark.usefixtures("frr_zebra_up")\n',
            "is an SR Linux test that uses frr_zebra_up",
        ),
        (
            "test_frr_l3_via_stack_live.py",
            _swap('pytestmark = pytest.mark.usefixtures("frr_zebra_up")', "pytestmark = []"),
            "does not use frr_zebra_up",
        ),
        (
            "test_frr_mgmt_driver_live.py",
            _swap(
                "@pytest.fixture(autouse=True)\n",
                f"{_NO_OP_FIXTURE}@pytest.fixture(autouse=True)\n",
            ),
            "defines frr_zebra_up",
        ),
        (
            "_lab_ssh.py",
            lambda s: s + f"\n\nimport pytest\n\n\n{_NO_OP_FIXTURE}",
            "_lab_ssh.py:",
        ),
        (
            "test_frr_l3_driver_live.py",
            lambda s: s + '\n\n@pytest.fixture(name="frr_zebra_up")\ndef _up():\n    pass\n',
            "defines frr_zebra_up",
        ),
        (
            "test_frr_l3_driver_live.py",
            lambda s: s + "\n\nfrr_zebra_up = pytest.fixture(lambda: None)\n",
            "defines frr_zebra_up",
        ),
    ],
    ids=[
        "mark-dropped",
        "other-fixture",
        "other-mark",
        "names-not-literal",
        "decorator-dropped",
        "srl-test-asks",
        "unclassified-test",
        "srl-module-asks",
        "via-stack-dropped",
        "module-local-no-op-override",
        "helper-module-override",
        "renamed-fixture-override",
        "assigned-override",
    ],
)
def test_fixture_scan_refuses_an_frr_test_that_skips_the_question(file_name, edit, reason):
    modules = _nos_lab_modules()
    modules[file_name] = edit(modules[file_name])
    problems = zebra_fixture_problems(modules)
    assert any(reason in problem for problem in problems), problems


def test_fixture_scan_refuses_a_conftest_in_a_subdirectory_that_overrides_the_fixture():
    modules = _nos_lab_modules()
    modules["sub/conftest.py"] = f"import pytest\n\n\n{_NO_OP_FIXTURE}"
    assert zebra_fixture_problems(modules) == [
        f"sub/conftest.py:5 defines {FIXTURE}, which only tests/nos_lab/conftest.py may"
    ]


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
    driver = modules["test_frr_l3_driver_live.py"].replace("pytestmark = [", "pytestmark: list = [")
    driver = driver.replace(
        'pytest.mark.usefixtures("frr_zebra_up")', 'pytest.mark.usefixtures(*["frr_zebra_up"])'
    )
    assert via_stack != modules["test_frr_l3_via_stack_live.py"]
    assert mgmt != modules["test_frr_mgmt_driver_live.py"]
    assert driver.count("pytestmark: list = [") == 1
    assert driver.count('usefixtures(*["frr_zebra_up"])') == 1
    modules["test_frr_l3_via_stack_live.py"] = via_stack
    modules["test_frr_mgmt_driver_live.py"] = mgmt
    modules["test_frr_l3_driver_live.py"] = driver
    modules["test_frr_extra_live.py"] = (
        "import pytest\n"
        "pytestmark = [pytest.mark.skipif(False, reason='x'), "
        'pytest.mark.usefixtures("other", "frr_zebra_up")]\n'
        "def test_new():\n"
        "    pass\n"
    )
    modules["_lab_ssh.py"] += "\n\ndef needs(frr_zebra_up):\n    return frr_zebra_up\n"
    assert zebra_fixture_problems(copy.deepcopy(modules)) == []


# ---------------------------------------------------------------------------
# 7. The VRF probes run after each suite's lab gate; the dialect suite asks once.
# ---------------------------------------------------------------------------

DRIVER_LIVE_PATH = NOS_LAB_DIR / "test_frr_l3_driver_live.py"
VIA_STACK_LIVE_PATH = NOS_LAB_DIR / "test_frr_l3_via_stack_live.py"
VRF_DIALECT_TESTS = (
    "test_the_lab_node_carries_the_vrf_fixture",
    "test_configure_and_remove_a_vrf_route_is_independently_verifiable",
    "test_a_route_naming_an_unknown_vrf_reports_failure",
)
VRF_VIA_STACK_TEST = "test_vrf_routing_intent_installs_in_the_real_vrf_via_stack_api"
VRF_PROBE_CALL = "exec nos-test-frr ip -br link"
ZEBRA_PROBE_CALL = "exec nos-test-frr vtysh -c show ip route summary"

# Answers the two probes the fixtures ask as a lab with zebra up and the VRF
# fixture present would, records every call, and refuses anything else.
_STUB_DOCKER = """#!/bin/sh
echo "$*" >> "$DOCKER_STUB_LOG"
if [ "$1" = exec ] && [ "$3" = ip ] && [ "$4" = -br ]; then
  printf 'lo UNKNOWN\\nblue UP\\ndummy0 UNKNOWN\\n'
  exit 0
fi
if [ "$1" = exec ] && [ "$3" = vtysh ]; then
  echo 'Route Source  Routes  FIB'
  exit 0
fi
echo 'stub docker: refused' >&2
exit 1
"""


def _setup_only(pytester, monkeypatch, module: Path, tests, port: int):
    """Run `tests` of the real `module` with `--setup-only` in a pytest
    subprocess, the FRR node at 127.0.0.1:`port`, the lab required, and the
    stub `docker` first on PATH. Returns the result and the stub's calls."""
    bin_dir = pytester.mkdir("stub-bin")
    docker = bin_dir / "docker"
    docker.write_text(_STUB_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    calls = pytester.path / "docker-calls.txt"
    calls.write_text("", encoding="utf-8")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("DOCKER_STUB_LOG", str(calls))
    monkeypatch.setenv("HERD_TEST_FRR_HOST", "127.0.0.1")
    monkeypatch.setenv("HERD_TEST_FRR_PORT", str(port))
    monkeypatch.setenv("HERD_TEST_NOS_REQUIRED", "1")
    _aim_inner_run(monkeypatch)
    result = pytester.runpytest_subprocess(
        *[f"{module}::{name}" for name in tests],
        "--setup-only",
        "-p",
        "no:randomly",
        "-p",
        "no:cacheprovider",
        "-rA",
        timeout=120,
    )
    return result, calls.read_text(encoding="utf-8").splitlines()


def test_the_dialect_vrf_tests_on_an_unreachable_lab_fail_with_the_gate_message(
    surroundings, pytester, monkeypatch
):
    result, calls = _setup_only(
        pytester, monkeypatch, DRIVER_LIVE_PATH, VRF_DIALECT_TESTS, _closed_port()
    )
    result.assert_outcomes(errors=3)
    gate = "HERD_TEST_NOS_REQUIRED is set but the NOS test lab FRR node is not reachable"
    failures = [line for line in result.outlines if re.match(rf"E\s+Failed: {gate}", line)]
    assert len(failures) == 3, result.outlines
    assert calls == [], "neither the zebra nor the VRF probe runs for an unreachable lab"


def test_the_dialect_vrf_probe_runs_once_for_all_three_tests(surroundings, pytester, monkeypatch):
    with socket.socket() as node:
        node.bind(("127.0.0.1", 0))
        node.listen(8)
        result, calls = _setup_only(
            pytester, monkeypatch, DRIVER_LIVE_PATH, VRF_DIALECT_TESTS, node.getsockname()[1]
        )
    result.assert_outcomes()
    assert "no tests ran" in result.stdout.str()
    assert calls.count(VRF_PROBE_CALL) == 1, calls
    assert calls.count(ZEBRA_PROBE_CALL) == 1, calls
    assert len(calls) == 2, calls


def test_the_via_stack_vrf_test_on_an_unreachable_lab_fails_with_the_gate_message(
    surroundings, pytester, monkeypatch
):
    """Before #1837 its VRF probe ran at import, found no fixture on a lab that
    was down, and skipped the test even under HERD_TEST_NOS_REQUIRED=1."""
    result, calls = _setup_only(
        pytester, monkeypatch, VIA_STACK_LIVE_PATH, (VRF_VIA_STACK_TEST,), _closed_port()
    )
    result.assert_outcomes(errors=1)
    assert "Failed: NOS test lab FRR node not reachable" in result.stdout.str()
    assert calls == []
