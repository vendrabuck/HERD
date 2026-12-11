"""Static pin: nothing sets uvicorn's keep-alive timeout for a HERD service.

The pooled internal client of #1346 drops an idle connection after
`KEEPALIVE_EXPIRY_SECONDS` (4.0, `services/common/herd_common/internal_client.py`),
below uvicorn's default keep-alive timeout of 5 seconds, so the client lets a
connection go before the sibling closes it, and never sends a call into a connection
the sibling is closing. `services/common/tests/test_internal_client.py` pins the expiry
below uvicorn's default; this guard pins that the default is what every service runs.
A keep-alive timeout set anywhere below fails it, whatever its value: a higher one is
safe for the client today, but a value set in one place is the place a lower one goes
next, and the client's expiry would then have to follow it.

Three words count. The option `--timeout-keep-alive`, alone or as
`--timeout-keep-alive=<n>`. The variable `UVICORN_TIMEOUT_KEEP_ALIVE`, which uvicorn's
command line reads the option from (its `auto_envvar_prefix` is `UVICORN`). And
`gunicorn`: a service started by gunicorn with uvicorn's worker class runs with
gunicorn's keep-alive, whose default (2 seconds) is not uvicorn's.

What is scanned, and what fails:

- Every compose file at the repository root (`docker-compose*.yml`,
  `docker-compose*.yaml`, `compose*.yml`, `compose*.yaml`), read as YAML (comments
  dropped, `<<` merges resolved, compose's `!override` and `!reset` read as their plain
  values, as `tests/unit/test_compose_ports.py` reads them): a service whose `command`
  or `entrypoint` (a string, or a list of strings joined with spaces) holds any of the
  three words anywhere in the text, so inside an `sh -c "..."` string, or as an
  `env NAME=value` argument, too; or whose `environment` (a mapping, or a list of
  `NAME=value` or `NAME`) names the variable.
- Every `services/*/Dockerfile`, read with `dockerfile_stages` (continuations joined,
  comments dropped): a CMD, ENTRYPOINT, or RUN whose arguments hold any of the three
  words, in exec or shell form (so a `NAME=value` prefix, and a RUN that writes the
  word into a script or a profile, too); an ENV that sets the variable
  (`ENV NAME=value ...` or `ENV NAME value`); or a heredoc body (`<<WORD` or `<<-WORD`,
  quoted or not, on any instruction) that holds any of the three words. A heredoc's
  body lines are read only as its body, never as instructions.
- The `Makefile`, each line with its comment dropped (from a `#` at the line's start or
  after whitespace): a line that holds any of the three words.
- Every `*.py` under `services/*/app/` and `services/common/herd_common/`, parsed: a
  call that passes a keyword `timeout_keep_alive` (as `uvicorn.run` and
  `uvicorn.Config` take it), an assignment to an attribute of that name, or a call to
  `setattr` whose second argument is that name as a string literal.

A word counts only whole: `--timeout-keep-alive-x`, `x--timeout-keep-alive` or
`gunicorn-x` is not it, and neither is a variable whose name only contains
`UVICORN_TIMEOUT_KEEP_ALIVE`. The scan cannot tell why a word is there, so it also
fails on a scanned line that only names one (a Makefile check that greps for it, a RUN
that installs gunicorn) and on a setting that restates the default of 5.

Limits (a setting this scan does not see): a word built from parts (`--timeout-$X`,
`"timeout_" + "keep_alive"`), passed through another variable (`$UVICORN_FLAGS`,
`uvicorn.run(**options)`, `setattr(config, name, 3)`), or set in a file the scan does
not read: a compose `env_file`, `.env` (compose passes a setting only through an
explicit `${VAR}` line, which the compose scan reads), a script an image runs, a base
image's environment, a config file handed to uvicorn or to gunicorn, or a compose file
outside the repository root. Another ASGI server (hypercorn, granian, daphne) has
keep-alive defaults of its own and is not named. A `#` inside a quoted string on a
Makefile line ends that line's scan early. The frontend image (nginx) and the images
under `infra/` run no HERD service and are not scanned; neither are tests, whose
stand-in siblings set a keep-alive on purpose.
`test_the_scan_reads_the_files_that_start_uvicorn` checks the scan against the files
on disk: every root compose file, a Dockerfile for every service with an
`app/main.py`, and every `*.py` under every service's `app/` and under `herd_common`.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
from pathlib import Path

import pytest

from tests.unit.test_build_args_wiring import dockerfile_stages
from tests.unit.test_compose_ports import _load_compose_text

REPO_ROOT = Path(__file__).resolve().parents[2]
OPTION = "--timeout-keep-alive"
VARIABLE = "UVICORN_TIMEOUT_KEEP_ALIVE"
KEYWORD = "timeout_keep_alive"

SERVER = "gunicorn"

_OPTION_WORD = re.compile(r"(?<![\w-])--timeout-keep-alive(?![\w-])")
_VARIABLE_WORD = re.compile(r"(?<!\w)UVICORN_TIMEOUT_KEEP_ALIVE(?!\w)")
_SERVER_WORD = re.compile(r"(?<![\w-])gunicorn(?![\w-])")
_WORDS = ((OPTION, _OPTION_WORD), (VARIABLE, _VARIABLE_WORD), (SERVER, _SERVER_WORD))
_MAKE_COMMENT = re.compile(r"(?:^|(?<=\s))#.*$")
_HEREDOC = re.compile(r"<<(-?)([\"']?)([A-Za-z_][\w.-]*)\2")
_COMPOSE_GLOBS = ("docker-compose*.yml", "docker-compose*.yaml", "compose*.yml", "compose*.yaml")


def _compose_files() -> list[Path]:
    return sorted({path for pattern in _COMPOSE_GLOBS for path in REPO_ROOT.glob(pattern)})


def _words_in(text: str) -> list[str]:
    """Which of the three words `text` holds, each whole."""
    return [word for word, pattern in _WORDS if pattern.search(text)]


def _dockerfiles() -> list[Path]:
    return sorted((REPO_ROOT / "services").glob("*/Dockerfile"))


def _python_files() -> list[Path]:
    roots = [
        *sorted((REPO_ROOT / "services").glob("*/app")),
        REPO_ROOT / "services/common/herd_common",
    ]
    return [path for root in roots for path in sorted(root.rglob("*.py"))]


def _command_text(value: object) -> str:
    if isinstance(value, list):
        return " ".join(str(word) for word in value)
    return "" if value is None else str(value)


def _environment_names(value: object) -> list[str]:
    if isinstance(value, dict):
        return [str(name) for name in value]
    if isinstance(value, list):
        return [str(item).split("=", 1)[0] for item in value]
    return []


def compose_problems(text: str, name: str = "compose") -> list[str]:
    data = _load_compose_text(text)
    problems = []
    for service, definition in (data.get("services") or {}).items():
        if not isinstance(definition, dict):
            continue
        for key in ("command", "entrypoint"):
            for word in _words_in(_command_text(definition.get(key))):
                problems.append(f"{name}: service {service} names {word} in its {key}")
        if VARIABLE in _environment_names(definition.get("environment")):
            problems.append(f"{name}: service {service} sets {VARIABLE} in its environment")
    return problems


def _env_names(arguments: str) -> list[str]:
    """The names an ENV instruction sets: `NAME=value ...` or `NAME value`."""
    words = shlex.split(arguments)
    if words and "=" not in words[0]:
        return words[:1]
    return [word.split("=", 1)[0] for word in words]


def _heredocs(text: str) -> list[tuple[int, range, str]]:
    """Each heredoc in a Dockerfile: (the line of the instruction that opens it, the
    lines of its body and its delimiter, its body). A body ends at the first line that
    is its word (with leading tabs dropped, for `<<-`), or at the end of the file."""
    lines = text.splitlines()
    found, index = [], 0
    while index < len(lines):
        opener = index + 1
        markers = [] if lines[index].lstrip().startswith("#") else _HEREDOC.findall(lines[index])
        index += 1
        for dash, _, word in markers:
            start = index
            while (
                index < len(lines) and (lines[index].lstrip("\t") if dash else lines[index]) != word
            ):
                index += 1
            found.append((opener, range(start + 1, index + 2), "\n".join(lines[start:index])))
            index += 1
    return found


def dockerfile_problems(text: str, name: str = "Dockerfile") -> list[str]:
    problems = []
    heredocs = _heredocs(text)
    in_a_body = {number for _, lines, _ in heredocs for number in lines}
    for stage in dockerfile_stages(text):
        for line, keyword, arguments in stage:
            if line in in_a_body:
                continue
            # The exec form's quotes do not touch the word: `"--timeout-keep-alive"` holds it.
            if keyword in ("CMD", "ENTRYPOINT", "RUN"):
                for word in _words_in(arguments):
                    problems.append(f"{name}:{line}: {keyword} names {word}")
            elif keyword == "ENV" and VARIABLE in _env_names(arguments):
                problems.append(f"{name}:{line}: ENV sets {VARIABLE}")
    for opener, _, body in heredocs:
        for word in _words_in(body):
            problems.append(f"{name}:{opener}: a heredoc names {word}")
    return problems


def makefile_problems(text: str, name: str = "Makefile") -> list[str]:
    problems = []
    for number, raw in enumerate(text.splitlines(), start=1):
        for word in _words_in(_MAKE_COMMENT.sub("", raw)):
            problems.append(f"{name}:{number}: names {word}")
    return problems


def python_problems(text: str, name: str = "module") -> list[str]:
    problems = []
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Call) and any(kw.arg == KEYWORD for kw in node.keywords):
            problems.append(f"{name}:{node.lineno}: a call passes {KEYWORD}")
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "setattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == KEYWORD
        ):
            problems.append(f"{name}:{node.lineno}: setattr sets {KEYWORD}")
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        for target in targets:
            if isinstance(target, ast.Attribute) and target.attr == KEYWORD:
                problems.append(f"{name}:{node.lineno}: assigns .{KEYWORD}")
    return problems


def _relative(path: Path) -> str:
    return str(path.relative_to(REPO_ROOT))


def test_nothing_sets_uvicorns_keep_alive_timeout():
    problems = []
    for path in _compose_files():
        problems += compose_problems(path.read_text(), _relative(path))
    for path in _dockerfiles():
        problems += dockerfile_problems(path.read_text(), _relative(path))
    problems += makefile_problems((REPO_ROOT / "Makefile").read_text())
    for path in _python_files():
        problems += python_problems(path.read_text(), _relative(path))
    assert problems == []


def test_the_scan_reads_the_files_that_start_uvicorn():
    """The scan is not blind: it reads every compose file at the root, among them the
    ones whose commands start a service's uvicorn, a Dockerfile per service whose CMD
    starts it, and every module of every service's app and of herd_common, so the place
    a keep-alive setting would go is in what it reads. The files on disk are listed here
    a second way (a name pattern over the root's entries, a walk of each tree), so a
    narrowed glob in the scan fails."""
    compose_name = re.compile(r"(?:docker-)?compose[^/]*\.ya?ml")
    on_disk = sorted(
        p for p in REPO_ROOT.iterdir() if p.is_file() and compose_name.fullmatch(p.name)
    )
    assert REPO_ROOT / "docker-compose.yml" in on_disk
    assert _compose_files() == on_disk
    apps = [p / "app" for p in (REPO_ROOT / "services").iterdir() if (p / "app/main.py").is_file()]
    modules = {
        Path(directory) / file
        for tree in [*apps, REPO_ROOT / "services/common/herd_common"]
        for directory, _, files in os.walk(tree)
        for file in files
        if file.endswith(".py")
    }
    assert len(apps) >= 12 and modules <= set(_python_files())
    compose_commands = [
        _command_text(definition.get("command"))
        for path in _compose_files()
        for definition in (_load_compose_text(path.read_text()).get("services") or {}).values()
        if isinstance(definition, dict)
    ]
    assert any(command.startswith("uvicorn ") for command in compose_commands)
    services = sorted(path.parents[1] for path in (REPO_ROOT / "services").glob("*/app/main.py"))
    assert [path.parent for path in _dockerfiles()] == services
    for path in _dockerfiles():
        stages = dockerfile_stages(path.read_text())
        cmds = [args for stage in stages for _, keyword, args in stage if keyword == "CMD"]
        assert cmds and json.loads(cmds[-1])[0] == "uvicorn", path
    assert REPO_ROOT / "services/common/herd_common/internal_client.py" in _python_files()


_COMPOSE_SETTING = [
    ("string-command", "    command: uvicorn app.main:app --timeout-keep-alive 3\n"),
    ("string-command-equals", "    command: uvicorn app.main:app --timeout-keep-alive=3\n"),
    (
        "list-command",
        '    command: ["uvicorn", "app.main:app", "--timeout-keep-alive", "3"]\n',
    ),
    ("sh-c-command", '    command: sh -c "uvicorn app.main:app --timeout-keep-alive 3"\n'),
    ("entrypoint", '    entrypoint: ["uvicorn", "--timeout-keep-alive=3"]\n'),
    ("environment-mapping", '    environment:\n      UVICORN_TIMEOUT_KEEP_ALIVE: "3"\n'),
    ("environment-list", "    environment:\n      - UVICORN_TIMEOUT_KEEP_ALIVE=3\n"),
    ("environment-list-bare", "    environment:\n      - UVICORN_TIMEOUT_KEEP_ALIVE\n"),
    (
        "sh-c-variable",
        '    command: sh -c "UVICORN_TIMEOUT_KEEP_ALIVE=3 exec uvicorn app.main:app"\n',
    ),
    (
        "env-entrypoint",
        '    entrypoint: ["env", "UVICORN_TIMEOUT_KEEP_ALIVE=3", "uvicorn", "app.main:app"]\n',
    ),
    ("gunicorn-command", "    command: gunicorn app.main:app -k uvicorn.workers.UvicornWorker\n"),
]


@pytest.mark.parametrize(("case", "body"), _COMPOSE_SETTING, ids=[c for c, _ in _COMPOSE_SETTING])
def test_a_compose_service_that_sets_the_keep_alive_fails(case, body):
    text = "services:\n  acl:\n    image: x\n" + body
    assert len(compose_problems(text)) == 1, case


def test_a_compose_setting_merged_in_from_an_anchor_fails():
    text = (
        "x-api: &api\n  command: uvicorn app.main:app --timeout-keep-alive 3\n"
        "services:\n  acl:\n    <<: *api\n    image: x\n"
    )
    assert compose_problems(text) == [
        "compose: service acl names --timeout-keep-alive in its command"
    ]


_COMPOSE_HONEST = [
    ("comment", "    # never pass --timeout-keep-alive here\n    command: uvicorn app.main:app\n"),
    ("other-option", "    command: uvicorn app.main:app --timeout-graceful-shutdown 3\n"),
    ("longer-option", "    command: uvicorn app.main:app --timeout-keep-alive-ms 3\n"),
    ("other-variable", '    environment:\n      HERD_TIMEOUT_KEEP_ALIVE: "3"\n'),
    ("longer-variable", "    environment:\n      UVICORN_TIMEOUT_KEEP_ALIVE_NOTE: x\n"),
    ("value-mentions-it", "    environment:\n      NOTE: UVICORN_TIMEOUT_KEEP_ALIVE\n"),
    ("longer-server-word", "    command: uvicorn app.main:app --root-path /gunicorn-x\n"),
    (
        "longer-variable-in-command",
        '    command: sh -c "UVICORN_TIMEOUT_KEEP_ALIVE_NOTE=1 exec uvicorn app.main:app"\n',
    ),
]


@pytest.mark.parametrize(("case", "body"), _COMPOSE_HONEST, ids=[c for c, _ in _COMPOSE_HONEST])
def test_a_compose_service_that_leaves_the_keep_alive_alone_passes(case, body):
    text = "services:\n  acl:\n    image: x\n" + body
    assert compose_problems(text) == [], case


_DOCKERFILE_SETTING = [
    ("exec-cmd", 'CMD ["uvicorn", "app.main:app", "--timeout-keep-alive", "3"]'),
    ("shell-cmd", "CMD uvicorn app.main:app --timeout-keep-alive=3"),
    ("entrypoint", 'ENTRYPOINT ["uvicorn", "--timeout-keep-alive", "3"]'),
    ("continued-cmd", "CMD uvicorn app.main:app \\\n    --timeout-keep-alive 3"),
    ("script-written", "RUN echo 'exec uvicorn app.main:app --timeout-keep-alive 3' > /start"),
    ("env-equals", "ENV UVICORN_TIMEOUT_KEEP_ALIVE=3"),
    ("env-equals-second", "ENV A=1 UVICORN_TIMEOUT_KEEP_ALIVE=3"),
    ("env-space", "ENV UVICORN_TIMEOUT_KEEP_ALIVE 3"),
    ("shell-cmd-variable", "CMD UVICORN_TIMEOUT_KEEP_ALIVE=3 uvicorn app.main:app"),
    (
        "exec-entrypoint-env",
        'ENTRYPOINT ["env", "UVICORN_TIMEOUT_KEEP_ALIVE=3", "uvicorn", "app.main:app"]',
    ),
    ("profile-written", "RUN echo 'export UVICORN_TIMEOUT_KEEP_ALIVE=3' >> /etc/profile"),
    ("gunicorn-cmd", 'CMD ["gunicorn", "app.main:app", "-k", "uvicorn.workers.UvicornWorker"]'),
    ("heredoc-run", "RUN <<EOF\nexport UVICORN_TIMEOUT_KEEP_ALIVE=3\nEOF"),
    (
        "heredoc-dash-quoted",
        "RUN <<-'SCRIPT'\n\techo uvicorn app.main:app --timeout-keep-alive 3 > /start\n\tSCRIPT",
    ),
    ("heredoc-copy", "COPY <<EOF /start.sh\nexec uvicorn app.main:app --timeout-keep-alive 3\nEOF"),
    # Read once, as the heredoc's body: not also as an ENV instruction.
    ("heredoc-env-line", "RUN <<EOF\nenv UVICORN_TIMEOUT_KEEP_ALIVE=3 uvicorn app.main:app\nEOF"),
]


@pytest.mark.parametrize(
    ("case", "line"), _DOCKERFILE_SETTING, ids=[c for c, _ in _DOCKERFILE_SETTING]
)
def test_a_dockerfile_that_sets_the_keep_alive_fails(case, line):
    text = f"FROM python:3.12-slim\n{line}\n"
    assert len(dockerfile_problems(text)) == 1, case


_DOCKERFILE_HONEST = [
    ("comment", "# CMD uvicorn app.main:app --timeout-keep-alive 3"),
    ("shipped-cmd", 'CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]'),
    ("build-arg", "ARG UVICORN_TIMEOUT_KEEP_ALIVE=3"),
    ("env-value-mentions-it", "ENV NOTE=UVICORN_TIMEOUT_KEEP_ALIVE"),
    ("label", "LABEL note=--timeout-keep-alive"),
    ("heredoc-without", "RUN <<EOF\npip install x\nEOF"),
    # The heredoc ends at its word: the line after it is an instruction again.
    ("after-a-heredoc", "RUN <<EOF\npip install x\nEOF\nENV NOTE=UVICORN_TIMEOUT_KEEP_ALIVE"),
    ("here-string", "RUN cat <<< x"),
    ("longer-server-word", "RUN pip install gunicorn-extras"),
]


@pytest.mark.parametrize(
    ("case", "line"), _DOCKERFILE_HONEST, ids=[c for c, _ in _DOCKERFILE_HONEST]
)
def test_a_dockerfile_that_leaves_the_keep_alive_alone_passes(case, line):
    text = f"FROM python:3.12-slim\n{line}\n"
    assert dockerfile_problems(text) == [], case


_MAKEFILE_SETTING = [
    ("recipe", "up:\n\tuvicorn app.main:app --timeout-keep-alive 3\n"),
    ("recipe-equals", "up:\n\t@cd x && uvicorn app.main:app --timeout-keep-alive=3; true\n"),
    ("export", "export UVICORN_TIMEOUT_KEEP_ALIVE := 3\n"),
    ("recipe-env", "up:\n\tUVICORN_TIMEOUT_KEEP_ALIVE=3 docker compose up -d\n"),
    # A `#` inside a word starts no comment: the setting after it is still read.
    (
        "hash-inside-a-word",
        "up:\n\tcurl -s http://x/#top && uvicorn app.main:app --timeout-keep-alive 3\n",
    ),
    ("gunicorn", "up:\n\tgunicorn app.main:app -k uvicorn.workers.UvicornWorker\n"),
]


@pytest.mark.parametrize(("case", "text"), _MAKEFILE_SETTING, ids=[c for c, _ in _MAKEFILE_SETTING])
def test_a_makefile_line_that_sets_the_keep_alive_fails(case, text):
    assert len(makefile_problems(text)) == 1, case


_MAKEFILE_HONEST = [
    ("comment", "# uvicorn's --timeout-keep-alive stays at its default\n"),
    ("trailing-comment", "up:\n\tdocker compose up -d  # not UVICORN_TIMEOUT_KEEP_ALIVE\n"),
    ("other-option", "up:\n\tuvicorn app.main:app --timeout-graceful-shutdown 3\n"),
]


@pytest.mark.parametrize(("case", "text"), _MAKEFILE_HONEST, ids=[c for c, _ in _MAKEFILE_HONEST])
def test_a_makefile_that_leaves_the_keep_alive_alone_passes(case, text):
    assert makefile_problems(text) == [], case


_PYTHON_SETTING = [
    ("run-keyword", "import uvicorn\nuvicorn.run(app, timeout_keep_alive=3)\n"),
    ("config-keyword", "from uvicorn import Config\nConfig(app, port=1, timeout_keep_alive=3)\n"),
    ("attribute", "config.timeout_keep_alive = 3\n"),
    ("annotated-attribute", "config.timeout_keep_alive: int = 3\n"),
    ("augmented-attribute", "config.timeout_keep_alive += 1\n"),
    ("setattr", 'setattr(config, "timeout_keep_alive", 3)\n'),
]


@pytest.mark.parametrize(("case", "text"), _PYTHON_SETTING, ids=[c for c, _ in _PYTHON_SETTING])
def test_python_that_sets_the_keep_alive_fails(case, text):
    assert len(python_problems(text)) == 1, case


_PYTHON_HONEST = [
    ("read", "limit = uvicorn.Config(app=None).timeout_keep_alive\n"),
    ("string", "NOTE = 'timeout_keep_alive stays at its default'\n"),
    ("other-keyword", "uvicorn.run(app, timeout_graceful_shutdown=3)\n"),
    ("local-name", "timeout_keep_alive = 3\n"),
    ("setattr-other", 'setattr(config, "timeout_graceful_shutdown", 3)\n'),
    ("getattr", 'limit = getattr(config, "timeout_keep_alive")\n'),
]


@pytest.mark.parametrize(("case", "text"), _PYTHON_HONEST, ids=[c for c, _ in _PYTHON_HONEST])
def test_python_that_leaves_the_keep_alive_alone_passes(case, text):
    assert python_problems(text) == [], case
