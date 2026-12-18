"""A database that did not get its schemas never looks healthy (issue #2117).

On a host with umask 077 a fresh clone's `infra/postgres/init.sql` is mode 600. The
postgres container's user cannot read the bind-mounted file, the image's first start
fails on it, the restart skips initialization because the data directory exists, and
a bare `pg_isready` health check then reported healthy a database with none of the
service schemas. Two pins, each tested here without Docker:

- the postgres health check in docker-compose.yml is healthy only when every schema
  init.sql creates exists: its schema list is read from the compose file and compared
  with init.sql's `CREATE SCHEMA` lines, and the check's own shell text (with compose's
  `$$` escapes undone, as compose hands it to the container) is run by `sh` with a
  STUB `psql` first on PATH, so the exit status for each answer, the user and
  database it connects as, and the line it prints are proven, not read;
- `make up` (`dev`), `prod`, `stack-up`, and the gate's `_master-stack-up` run
  `_assert-init-files-readable` first, which runs `scripts/check_init_files_readable.sh`
  on POSTGRES_INIT_FILES; the script is run here on scratch files at several modes,
  the Makefile's list is compared with the init files docker-compose.yml mounts, and
  one test runs real `make dev` in a scratch copy of the checkout to prove a refusal
  stops before `docker compose up` (a stub `docker` records every call).

Limits: the SQL itself (`to_regnamespace`, `unnest`, `bool_and`) is proven only by a
real Postgres, which no test here starts; the pull request's reproduction ran it on
the compose file's image. The script checks the other-read bit only; it does not
know the container's uid, so a file at 640 whose group happened to match is still
refused. Only the files named in POSTGRES_INIT_FILES are checked, not every bind
mount in the compose files.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.unit.test_postgres_init import init_files

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_init_files_readable.sh"
MAKEFILE = REPO_ROOT / "Makefile"
INIT_SQL = REPO_ROOT / "infra" / "postgres" / "init.sql"
HAS_MAKE = shutil.which("make") is not None
DEAD_DOCKER_HOST = "unix:///nonexistent/herd-test-no-daemon.sock"
UNHEALTHY_LINE = (
    "not ready, or a schema infra/postgres/init.sql creates is missing "
    "(see docs/TROUBLESHOOTING.md)"
)


def _init_schemas() -> list[str]:
    return re.findall(r"^CREATE SCHEMA IF NOT EXISTS (\w+);$", INIT_SQL.read_text(), re.M)


def _healthcheck_shell() -> str:
    """The CMD-SHELL text as the container receives it (compose's `$$` undone)."""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    test = compose["services"]["postgres"]["healthcheck"]["test"]
    assert test[0] == "CMD-SHELL" and len(test) == 2, test
    raw = test[1]
    # Every `$` is escaped, so compose interpolates nothing and the container's own
    # POSTGRES_USER and POSTGRES_DB are used, never the host's.
    assert re.search(r"(?<!\$)\$(?!\$)", raw.replace("$$", "")) is None, raw
    return raw.replace("$$", "$")


def _checked_schemas(shell: str) -> list[str]:
    match = re.search(r"ARRAY\[([^\]]*)\]", shell)
    assert match, shell
    return re.findall(r"'(\w+)'", match.group(1))


def test_healthcheck_checks_exactly_the_schemas_init_sql_creates():
    schemas = _init_schemas()
    assert len(schemas) == 11, schemas
    assert _checked_schemas(_healthcheck_shell()) == schemas


@pytest.mark.parametrize(
    "shell",
    [
        "x ARRAY['auth', 'inventory'] y",
        "x ARRAY['inventory', 'auth', 'reservations'] y",
    ],
)
def test_the_schema_list_comparison_refuses_a_list_that_differs(shell):
    assert _checked_schemas(shell) != _init_schemas()


def _run_healthcheck(tmp_path: Path, answer: str, rc: int = 0, **env: str | None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = tmp_path / "psql-calls"
    stub = bin_dir / "psql"
    stub.write_text(
        "#!/bin/sh\n"
        f'for a in "$@"; do printf "%s\\n" "$a"; done > "{calls}"\n'
        '[ -n "$STUB_ANSWER" ] && printf "%s\\n" "$STUB_ANSWER"\n'
        'exit "$STUB_RC"\n'
    )
    stub.chmod(0o755)
    base = {k: v for k, v in os.environ.items() if k not in ("POSTGRES_USER", "POSTGRES_DB")}
    base.update({"PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB_ANSWER": answer})
    base["STUB_RC"] = str(rc)
    for key, value in env.items():
        if value is not None:
            base[key] = value
    result = subprocess.run(
        ["sh", "-c", _healthcheck_shell()], env=base, capture_output=True, text=True, timeout=30
    )
    args = calls.read_text().splitlines() if calls.exists() else []
    return result, args


def _connect_args(args: list[str]) -> tuple[str, str]:
    return args[args.index("-U") + 1], args[args.index("-d") + 1]


def test_healthcheck_is_healthy_only_when_every_schema_exists(tmp_path):
    result, args = _run_healthcheck(tmp_path, "t", POSTGRES_USER="herd", POSTGRES_DB="herd")
    assert result.returncode == 0, result
    assert result.stdout == ""
    query = args[args.index("-c") + 1]
    assert query.startswith("SELECT bool_and(to_regnamespace(s) IS NOT NULL) FROM unnest(ARRAY[")
    assert _checked_schemas(query) == _init_schemas()
    assert args[0] == "-XtA", args  # no psqlrc, tuples only, unaligned


@pytest.mark.parametrize(
    ("answer", "rc"),
    [
        ("f", 0),  # a schema is missing (the volume issue #2117 left)
        ("", 0),  # bool_and over nothing (cannot happen with a list, still not healthy)
        ("", 2),  # the server is not answering yet
        ("t t", 0),  # anything but exactly `t`
    ],
)
def test_healthcheck_is_unhealthy_and_says_why_otherwise(tmp_path, answer, rc):
    result, _ = _run_healthcheck(tmp_path, answer, rc, POSTGRES_USER="herd", POSTGRES_DB="herd")
    assert result.returncode == 1, result
    assert result.stdout == UNHEALTHY_LINE + "\n"


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"POSTGRES_USER": "labadmin", "POSTGRES_DB": "labdb"}, ("labadmin", "labdb")),
        ({"POSTGRES_USER": "labadmin", "POSTGRES_DB": ""}, ("labadmin", "labadmin")),
        ({"POSTGRES_USER": "labadmin"}, ("labadmin", "labadmin")),
        ({"POSTGRES_USER": ""}, ("postgres", "postgres")),
        ({}, ("postgres", "postgres")),
    ],
)
def test_healthcheck_connects_as_the_image_initialized(tmp_path, env, expected):
    """The postgres image's defaults: an empty user is `postgres`, an empty database
    is the user's name, so the check reads the database init.sql ran in."""
    _, args = _run_healthcheck(tmp_path, "t", **env)
    assert _connect_args(args) == expected


def _script(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", str(SCRIPT), *args], capture_output=True, text=True, timeout=30, cwd=cwd
    )


def _refusal(name: str, mode: str) -> str:
    return (
        f"Refusing to start: {name} is not readable by the postgres container (mode {mode}).\n"
        f"  Run: chmod a+r {name}   (or clone with umask 022).\n"
        "  A database volume an earlier start created while the file was unreadable has no "
        "service schemas and stays unhealthy; see 'Postgres is unhealthy: a schema init.sql "
        "creates is missing' in docs/TROUBLESHOOTING.md.\n"
    )


@pytest.mark.parametrize(("mode", "shown"), [(0o600, "-rw-------"), (0o640, "-rw-r-----")])
def test_script_refuses_a_file_others_cannot_read(tmp_path, mode, shown):
    (tmp_path / "init.sql").write_text("SELECT 1;\n")
    (tmp_path / "init.sql").chmod(mode)
    result = _script("init.sql", cwd=tmp_path)
    assert result.returncode == 1
    assert result.stdout == _refusal("init.sql", shown)
    assert result.stderr == ""


@pytest.mark.parametrize("mode", [0o644, 0o604, 0o444])
def test_script_accepts_a_file_others_can_read(tmp_path, mode):
    (tmp_path / "init.sql").write_text("SELECT 1;\n")
    (tmp_path / "init.sql").chmod(mode)
    result = _script("init.sql", cwd=tmp_path)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def test_script_reports_every_unreadable_file_and_judges_a_link_by_its_target(tmp_path):
    for name, mode in (("a.sql", 0o600), ("b.sql", 0o644), ("c.sql", 0o600)):
        (tmp_path / name).write_text("SELECT 1;\n")
        (tmp_path / name).chmod(mode)
    (tmp_path / "to-a.sql").symlink_to("a.sql")
    (tmp_path / "to-b.sql").symlink_to("b.sql")
    result = _script("a.sql", "b.sql", "to-b.sql", "c.sql", "to-a.sql", cwd=tmp_path)
    assert result.returncode == 1
    assert result.stdout == (
        _refusal("a.sql", "-rw-------")
        + _refusal("c.sql", "-rw-------")
        + _refusal("to-a.sql", "-rw-------")
    )


def test_script_missing_file_and_no_argument_are_usage_errors(tmp_path):
    missing = _script("nope.sql", cwd=tmp_path)
    assert missing.returncode == 2
    assert missing.stderr == (
        "nope.sql does not exist; it is mounted into the postgres container as an init file.\n"
    )
    none = _script(cwd=tmp_path)
    assert none.returncode == 2
    assert none.stderr.startswith("usage: ")


def _rule(target: str) -> tuple[list[str], list[str]]:
    lines = MAKEFILE.read_text().splitlines()
    for i, line in enumerate(lines):
        if line.startswith(f"{target}:") and not line.startswith(f"{target}::"):
            prereqs = line[len(target) + 1 :].split("##")[0].split()
            recipe = []
            for body in lines[i + 1 :]:
                if not body.startswith("\t"):
                    break
                recipe.append(body)
            return prereqs, recipe
    raise AssertionError(f"no rule for {target}")


@pytest.mark.parametrize("target", ["dev", "prod", "stack-up", "_master-stack-up"])
def test_start_targets_check_the_init_files_first(target):
    prereqs, _ = _rule(target)
    assert "_assert-init-files-readable" in prereqs, prereqs
    # Before anything that builds or starts: certs is the last prerequisite.
    assert prereqs.index("_assert-init-files-readable") < prereqs.index("certs"), prereqs


def test_the_guard_checks_the_init_files_compose_mounts():
    _, recipe = _rule("_assert-init-files-readable")
    assert recipe == ["\t@sh scripts/check_init_files_readable.sh $(POSTGRES_INIT_FILES)"]
    definition = [
        line.split(":=", 1)[1].split()
        for line in MAKEFILE.read_text().splitlines()
        if line.startswith("POSTGRES_INIT_FILES :=")
    ]
    mounted = [p.relative_to(REPO_ROOT).as_posix() for p in init_files()]
    assert definition == [mounted]


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(("mode", "starts"), [(0o600, False), (0o644, True)])
def test_make_dev_stops_before_compose_on_an_unreadable_init_file(tmp_path, mode, starts):
    root = tmp_path / "herd-public"
    (root / "scripts").mkdir(parents=True)
    (root / "infra" / "postgres").mkdir(parents=True)
    shutil.copy2(MAKEFILE, root / "Makefile")
    for name in ("check_init_files_readable.sh", "check_gateway_ports_free.sh", "make_certs.sh"):
        shutil.copy2(REPO_ROOT / "scripts" / name, root / "scripts" / name)
    init = root / "infra" / "postgres" / "init.sql"
    init.write_text("SELECT 1;\n")
    init.chmod(mode)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "docker-calls"
    (bin_dir / "docker").write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        'if [ "$1 $2" = "compose config" ]; then echo "name: herd-public"; fi\n'
        "exit 0\n"
    )
    (bin_dir / "docker").chmod(0o755)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("HERD_", "STACK", "COMPOSE_", "POSTGRES_"))
    }
    env.update(
        {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "DOCKER_HOST": DEAD_DOCKER_HOST,
            "HERD_BUILD": "test",
            "HERD_BUILD_DATE": "",
        }
    )
    result = subprocess.run(
        ["make", "-s", "-C", str(root), "dev"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    ran = calls.read_text().splitlines() if calls.exists() else []
    started = any(c.startswith("compose up") for c in ran)
    if starts:
        assert result.returncode == 0, result.stdout + result.stderr
        assert started, ran
    else:
        assert result.returncode != 0
        assert _refusal("infra/postgres/init.sql", "-rw-------") in result.stdout
        assert not started, ran
