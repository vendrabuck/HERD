"""A database that did not get its schemas never looks healthy (issue #2117).

On a host whose umask takes read access away from other users (077 gives mode 600, 027
gives 640), a fresh clone's `infra/postgres/init.sql` is not readable by others. The
postgres container's user cannot read the bind-mounted file, the image's first start
fails on it, the restart skips initialization because the data directory exists, and
a bare `pg_isready` health check then reported healthy a database with none of the
service schemas. Two pins, each tested here without Docker:

- the postgres health check in docker-compose.yml is healthy only when the server
  answers AND the eleven FROZEN schemas exist (OPS-SCHEMA-17). The check proves that
  init.sql ran on the volume, not that today's list of schemas is present: the names it
  asks for are exactly FROZEN_SCHEMAS below, the eleven every release from v0.1.0 to
  v0.9.0 creates, and that set never grows. A volume any release initialized
  therefore passes under every later release. Adding a twelfth name would make the
  postgres of every deployment upgraded in place unhealthy (its volume keeps the old
  schemas and init.sql does not run again), so every service that waits on
  `service_healthy` would stay stopped: an upgrade outage. A service added after
  0.9.0 creates its own schema at start instead (`CREATE SCHEMA IF NOT EXISTS` before
  `create_all_and_stamp`, as services/ai-orchestrator/app/main.py does) and adds no
  line to init.sql. What is read: the check's shell text, with compose's `$$`
  escapes undone (as compose hands it to the container), is run by `sh` with STUB
  `pg_isready` and `psql` first on PATH, so its exit status and health-log line for
  each answer, and each program's whole argument list (one query, the user and
  database it connects as), are proven, not read. The
  query psql receives is pinned whole: its text with the ARRAY's contents taken out
  must equal QUERY_TEMPLATE (whitespace runs count as one space), the ARRAY must hold
  only single-quoted names, and those names, compared as a set (their order is not
  the invariant), must be FROZEN_SCHEMAS. Each frozen name must also be a
  `CREATE SCHEMA IF NOT EXISTS` line of init.sql (that it creates nothing more is
  pinned by tests/unit/test_postgres_init.py). The check
  may not be disabled, and no overlay compose file in the repository root
  (`docker-compose*.yml`, untracked local ones included) may give postgres a
  healthcheck of its own.
- `make up` (`dev`), `prod`, `stack-up`, and the gate's `_master-stack-up` list
  `_assert-init-files-readable` among their prerequisites (a rule line continued with
  a backslash is read whole, and text from the first `#` not escaped by a backslash
  is a comment, as make reads it; the order among the prerequisites is not checked,
  since make runs them all before the recipe), which runs
  `scripts/check_init_files_readable.sh` on POSTGRES_INIT_FILES; the script is run
  here on scratch files at several modes, the remedy command it prints is run on a
  committed scratch git checkout made under umask 077 and 027 (one tracked file
  missing, untracked files and a folder beside them), the Makefile's list is compared
  with the init files docker-compose.yml mounts, and one test runs real `make dev` in a
  scratch copy of the checkout to prove a refusal stops before `docker compose up` (a
  stub `docker` records every call).

Limits: the SQL itself (`to_regnamespace`, `unnest`, `bool_and`) and the real
`pg_isready` and `psql` are proven only by a real Postgres, which no test here starts;
the pull request's reproduction ran them on the compose file's image. The check
needs a password-less login over the container's local socket (the image's default
`trust` rule); with a custom pg_hba.conf or `POSTGRES_INITDB_ARGS=--auth-local=...` it
stays unhealthy with its own line, which no test here can produce for real. The
rule that a new service creates its own schema is scanned as text by
tests/unit/test_schema_placement_and_logging_wiring.py, which cannot see that the
statement runs; CI's `integration` job starts every service on a fresh volume, where
a new service whose statement does not run first fails at start. The script checks
the other-read bit only; it does not know the container's uid, so a file at 640 whose
group happened to match is still refused. Only the files named in POSTGRES_INIT_FILES
are checked, not every file the images are built from: a checkout whose init.sql
alone was made readable passes here and its service images still cannot read their
code.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.unit.test_compose_ports import _load_compose_text
from tests.unit.test_postgres_init import init_files

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_init_files_readable.sh"
MAKEFILE = REPO_ROOT / "Makefile"
INIT_SQL = REPO_ROOT / "infra" / "postgres" / "init.sql"
HAS_MAKE = shutil.which("make") is not None
HAS_GIT = shutil.which("git") is not None
DEAD_DOCKER_HOST = "unix:///nonexistent/herd-test-no-daemon.sock"

# FROZEN. The schemas every release from v0.1.0 to v0.9.0 creates on a fresh volume.
# The health check asks for exactly these and for nothing else, forever; see the
# module docstring for why a twelfth name is an upgrade outage.
FROZEN_SCHEMAS = frozenset(
    {
        "auth",
        "inventory",
        "reservations",
        "acl",
        "user_profile",
        "cabling",
        "execution",
        "notifications",
        "ai_orchestrator",
        "integration",
        "secrets",
    }
)
QUERY_TEMPLATE = "SELECT bool_and(to_regnamespace(s) IS NOT NULL) FROM unnest(ARRAY[{names}]) AS s"
NO_SERVER_LINE = "postgres is not accepting connections yet (see docs/TROUBLESHOOTING.md)"
NO_LOGIN_LINE = (
    "postgres accepts connections, but psql could not log in as POSTGRES_USER over the "
    "local socket, or the query failed (see docs/TROUBLESHOOTING.md)"
)
SCHEMA_MISSING_LINE = (
    "a schema infra/postgres/init.sql has created since v0.1.0 is missing from this "
    "database (see docs/TROUBLESHOOTING.md)"
)
OUTAGE = (
    "the health check must never ask for a schema outside the frozen eleven: a "
    "deployment upgraded in place keeps its volume, init.sql does not run again, so the "
    "new schema is missing there, postgres stays unhealthy, and no service starts (an "
    "upgrade outage). A new service creates its own schema at start instead "
    "(OPS-SCHEMA-17)"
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


def _query_problems(query: str) -> list[str]:
    """What is wrong with the health check's query; empty when it is the frozen check."""
    text = " ".join(query.split())
    arrays = re.findall(r"ARRAY\[([^\]]*)\]", text)
    if len(arrays) != 1:
        return [f"the query must hold exactly one ARRAY[...], found {len(arrays)}: {text}"]
    contents = arrays[0]
    names = re.findall(r"'(\w+)'", contents)
    problems = []
    if contents != ", ".join(f"'{name}'" for name in names):
        problems.append(f"the ARRAY must hold only quoted schema names: {contents}")
    template = text.replace(f"ARRAY[{contents}]", "ARRAY[{names}]")
    if template != QUERY_TEMPLATE:
        problems.append(f"the query must be exactly {QUERY_TEMPLATE!r}, got {template!r}")
    if len(names) != len(set(names)):
        problems.append(f"a schema is named twice: {names}")
    extra = sorted(set(names) - FROZEN_SCHEMAS)
    if extra:
        problems.append(f"{extra}: {OUTAGE}")
    missing = sorted(FROZEN_SCHEMAS - set(names))
    if missing:
        problems.append(
            f"{missing}: the check must ask for every frozen schema, or a volume whose "
            "init.sql run failed part way could pass"
        )
    return problems


def _run_healthcheck(
    tmp_path: Path, answer: str, rc: int = 0, ready_rc: int = 0, **env: str | None
):
    """Run the check with stub pg_isready and psql; return the result and their calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = tmp_path / "calls"
    for name, code in (
        ("psql", '[ -n "$STUB_ANSWER" ] && printf "%s\\n" "$STUB_ANSWER"\nexit "$STUB_RC"\n'),
        ("pg_isready", 'exit "$STUB_READY_RC"\n'),
    ):
        stub = bin_dir / name
        stub.write_text(
            "#!/bin/sh\n"
            f'{{ printf "{name}"; for a in "$@"; do printf "\\0%s" "$a"; done; echo; }}'
            f' >> "{calls}"\n' + code
        )
        stub.chmod(0o755)
    base = {k: v for k, v in os.environ.items() if k not in ("POSTGRES_USER", "POSTGRES_DB")}
    base.update({"PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB_ANSWER": answer})
    base["STUB_RC"] = str(rc)
    base["STUB_READY_RC"] = str(ready_rc)
    for key, value in env.items():
        if value is not None:
            base[key] = value
    result = subprocess.run(
        ["sh", "-c", _healthcheck_shell()], env=base, capture_output=True, text=True, timeout=30
    )
    ran = [line.split("\0") for line in calls.read_text().splitlines()] if calls.exists() else []
    return result, ran


def _connect_args(args: list[str]) -> tuple[str, str]:
    return args[args.index("-U") + 1], args[args.index("-d") + 1]


def _psql_query(tmp_path: Path) -> str:
    _, ran = _run_healthcheck(tmp_path, "t", POSTGRES_USER="herd", POSTGRES_DB="herd")
    psql = [call[1:] for call in ran if call[0] == "psql"]
    assert len(psql) == 1, ran
    return psql[0][psql[0].index("-c") + 1]


def test_healthcheck_asks_for_exactly_the_frozen_schemas(tmp_path):
    assert _query_problems(_psql_query(tmp_path)) == []


def test_no_compose_file_disables_or_replaces_the_check():
    """The stacks layer docker-compose.override.yml, docker-compose.ai-mock.yml, and
    docker-compose.stack.yml over the base file; a `healthcheck` for postgres in any of
    them would replace the pinned one for the stacks that load it."""
    base = _load_compose_text((REPO_ROOT / "docker-compose.yml").read_text())
    assert not base["services"]["postgres"]["healthcheck"].get("disable")
    overlays = sorted(
        p for p in REPO_ROOT.glob("docker-compose*.yml") if p.name != "docker-compose.yml"
    )
    assert overlays, "no overlay compose files found"
    for path in overlays:
        services = _load_compose_text(path.read_text()).get("services") or {}
        assert "healthcheck" not in (services.get("postgres") or {}), path.name


def test_every_frozen_schema_is_created_by_init_sql():
    missing = sorted(FROZEN_SCHEMAS - set(_init_schemas()))
    assert not missing, (
        f"{missing}: init.sql must keep creating every schema the health check asks "
        "for, or a fresh volume would never turn healthy"
    )


@pytest.mark.parametrize(
    "names",
    [
        sorted(FROZEN_SCHEMAS),
        sorted(FROZEN_SCHEMAS, reverse=True),
    ],
)
def test_the_query_check_accepts_the_frozen_set_in_any_order_and_layout(names):
    listed = ",\n   ".join(f"'{name}'" for name in names)
    query = QUERY_TEMPLATE.replace("{names}", listed).replace(" FROM ", "\n  FROM ")
    assert _query_problems(query) == []


def _frozen_query(old: str = "", new: str = "", end: str = "") -> str:
    """The frozen query, with one text replaced and a tail appended."""
    names = ", ".join(f"'{name}'" for name in sorted(FROZEN_SCHEMAS))
    query = QUERY_TEMPLATE.replace("{names}", names)
    assert old in query, old
    return (query.replace(old, new, 1) if old else query) + end


@pytest.mark.parametrize(
    ("query", "reported"),
    [
        (_frozen_query(), None),
        (_frozen_query("'user_profile'", "'user_profile', 'newsvc'"), "upgrade outage"),
        (_frozen_query("'auth'", "'auth_v2'"), "upgrade outage"),
        (_frozen_query("'secrets', "), "every frozen schema"),
        (_frozen_query(end=" WHERE s = 'auth'"), "must be exactly"),
        (_frozen_query("bool_and", "bool_or"), "must be exactly"),
        (_frozen_query("IS NOT NULL", "IS NULL"), "must be exactly"),
        (_frozen_query("SELECT", "SELECT true OR"), "must be exactly"),
        (_frozen_query("'auth'", "'auth', 'auth'"), "named twice"),
        (_frozen_query("'auth'", "s.x"), "only quoted schema names"),
        (_frozen_query("'auth'", "'auth' || ''"), "only quoted schema names"),
        (_frozen_query(end=" UNION SELECT 1 FROM unnest(ARRAY['x']) AS s"), "exactly one ARRAY"),
    ],
)
def test_the_query_check_reports_each_way_a_query_differs(query, reported):
    problems = _query_problems(query)
    if reported is None:
        assert problems == []
    else:
        assert any(reported in p for p in problems), problems


def test_healthcheck_is_healthy_only_when_every_schema_exists(tmp_path):
    result, ran = _run_healthcheck(tmp_path, "t", POSTGRES_USER="herd", POSTGRES_DB="herd")
    assert (result.returncode, result.stdout) == (0, ""), result
    # Each program's whole argument list: no psqlrc, never a password prompt, tuples
    # only, and exactly one query (a second `-c` would print a second answer).
    assert ran == [
        ["pg_isready", "-q", "-U", "herd", "-d", "herd"],
        ["psql", "-XwtA", "-U", "herd", "-d", "herd", "-c", ran[1][-1]],
    ], ran


@pytest.mark.parametrize(
    ("ready_rc", "answer", "rc", "line", "programs"),
    [
        (2, "t", 0, NO_SERVER_LINE, ["pg_isready"]),  # no answer: psql is not run
        (1, "t", 0, NO_SERVER_LINE, ["pg_isready"]),  # rejecting connections (starting)
        (0, "", 2, NO_LOGIN_LINE, ["pg_isready", "psql"]),  # cannot log in
        (0, "", 1, NO_LOGIN_LINE, ["pg_isready", "psql"]),  # the query failed
        (0, "f", 0, SCHEMA_MISSING_LINE, ["pg_isready", "psql"]),  # issue #2117's volume
        (0, "", 0, SCHEMA_MISSING_LINE, ["pg_isready", "psql"]),  # anything but `t`
        (0, "t t", 0, SCHEMA_MISSING_LINE, ["pg_isready", "psql"]),
    ],
)
def test_healthcheck_is_unhealthy_and_says_why_otherwise(
    tmp_path, ready_rc, answer, rc, line, programs
):
    result, ran = _run_healthcheck(
        tmp_path, answer, rc, ready_rc, POSTGRES_USER="herd", POSTGRES_DB="herd"
    )
    assert result.returncode == 1, result
    assert result.stdout == line + "\n"
    assert [call[0] for call in ran] == programs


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
    _, ran = _run_healthcheck(tmp_path, "t", **env)
    assert [_connect_args(call[1:]) for call in ran] == [expected, expected]


def _script(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", str(SCRIPT), *args], capture_output=True, text=True, timeout=30, cwd=cwd
    )


REMEDY_COMMAND = (
    "git ls-files -z | xargs -0 chmod a+rX; "
    "git ls-tree -r -d -z --name-only HEAD | xargs -0 chmod a+rx"
)
REMEDY = (
    "  The checkout was made under a umask that takes read access away from other users "
    "(077 or 027, for example), so the service images built "
    "from it cannot read their own code either: fix the whole checkout, not this file.\n"
    "  Clone again under umask 022, or run this in the checkout's top directory, then run "
    "make up again, which rebuilds the images:\n"
    f"    {REMEDY_COMMAND}\n"
    "  It makes every tracked file readable and every directory of the checked-out commit "
    "below the top one readable and searchable; it changes nothing untracked, so .env and the "
    "TLS key keep their modes. A checkout made under such a umask is not expected to work "
    "beyond that.\n"
    "  A database volume an earlier start created while the file was unreadable has no "
    "service schemas and stays unhealthy; see 'Postgres is unhealthy: a schema init.sql "
    "creates is missing' in docs/TROUBLESHOOTING.md.\n"
)


def _refusal(name: str, mode: str) -> str:
    return f"Refusing to start: {name} is not readable by the postgres container (mode {mode}).\n"


@pytest.mark.parametrize(("mode", "shown"), [(0o600, "-rw-------"), (0o640, "-rw-r-----")])
def test_script_refuses_a_file_others_cannot_read(tmp_path, mode, shown):
    (tmp_path / "init.sql").write_text("SELECT 1;\n")
    (tmp_path / "init.sql").chmod(mode)
    result = _script("init.sql", cwd=tmp_path)
    assert result.returncode == 1
    assert result.stdout == _refusal("init.sql", shown) + REMEDY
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
        + REMEDY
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


def _rule(target: str, text: str | None = None) -> tuple[list[str], list[str]]:
    """The prerequisites and recipe lines of `target`'s rule; a rule line continued
    with a trailing backslash is read whole, and, as make reads it, a comment starts
    at the first `#` not escaped by a backslash and runs to the end of the joined
    line (a comment line that ends in a backslash takes the next line with it)."""
    lines = (MAKEFILE.read_text() if text is None else text).splitlines()
    for i, line in enumerate(lines):
        if line.startswith(f"{target}:") and not line.startswith(f"{target}::"):
            head, end = line, i
            while head.endswith("\\") and end + 1 < len(lines):
                end += 1
                head = head[:-1] + " " + lines[end]
            prereqs = re.split(r"(?<!\\)#", head[len(target) + 1 :], maxsplit=1)[0].split()
            recipe = []
            for body in lines[end + 1 :]:
                if not body.startswith("\t"):
                    break
                recipe.append(body)
            return prereqs, recipe
    raise AssertionError(f"no rule for {target}")


@pytest.mark.parametrize("target", ["dev", "prod", "stack-up", "_master-stack-up"])
def test_start_targets_check_the_init_files_first(target):
    """Make runs every prerequisite before the recipe that builds and starts the stack,
    so membership is the invariant; their order among themselves is not checked."""
    prereqs, _ = _rule(target)
    assert "_assert-init-files-readable" in prereqs, prereqs


@pytest.mark.parametrize(
    ("rule", "found"),
    [
        ("dev: a _assert-init-files-readable certs  ## x\n\tup\n", True),
        ("dev: _assert-init-files-readable a certs\n\tup\n", True),
        ("dev: a \\\n\t_assert-init-files-readable certs  ## x\n\tup\n", True),
        ("dev: a \\\n  certs \\\n  _assert-init-files-readable\n\tup\n", True),
        ("dev: a certs  ## _assert-init-files-readable\n\tup\n", False),
        ("dev: a certs  # _assert-init-files-readable\n\tup\n", False),
        ("dev: a certs# _assert-init-files-readable\n\tup\n", False),
        ("dev: a # c \\\n  _assert-init-files-readable\n\tup\n", False),
        ("dev: a\\#b _assert-init-files-readable\n\tup\n", True),
        ("dev: a certs\n\t_assert-init-files-readable\n", False),
        ("dev:: a _assert-init-files-readable\n\tup\n", None),
    ],
)
def test_the_rule_reader_follows_continuations_and_ignores_comments_and_recipes(rule, found):
    if found is None:
        with pytest.raises(AssertionError, match="no rule for dev"):
            _rule("dev", rule)
        return
    prereqs, recipe = _rule("dev", rule)
    assert ("_assert-init-files-readable" in prereqs) is found
    assert recipe and recipe[-1].startswith("\t")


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


@pytest.mark.skipif(not HAS_GIT, reason="git is not installed")
@pytest.mark.parametrize("umask", [0o077, 0o027])
def test_the_printed_remedy_opens_the_tracked_files_and_directories_only(tmp_path, umask):
    """The command the refusal prints, run on a committed checkout made under a umask
    that takes read access away from other users, with one tracked file missing from
    the working tree: the preflight refuses it first; afterwards every tracked file
    present is readable by others (an executable one executable too) and every
    directory of the commit, a name with a space included, readable and searchable,
    although chmod failed on the missing file. Nothing untracked changes: the .env
    and TLS key, which HERD writes at mode 600, a folder of the operator's own and
    the file in it, and the top directory and .git keep their modes."""
    shown = [line.strip() for line in REMEDY.splitlines() if line.startswith("    ")]
    assert shown == [REMEDY_COMMAND]
    repo = tmp_path / "checkout"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    git += ["-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
    tracked = (
        "infra/postgres/init.sql",
        "services/svc/app/main.py",
        "scripts/run.sh",
        "odd dir/with space.txt",
        "docs/gone.md",
    )
    old = os.umask(umask)
    try:
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
        for rel in tracked:
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text("x\n")
        (repo / "scripts" / "run.sh").chmod(0o700)
        subprocess.run([*git, "add", *tracked], cwd=repo, check=True, env=env)
        subprocess.run([*git, "commit", "-q", "-m", "scratch"], cwd=repo, check=True, env=env)
        (repo / "docs" / "gone.md").unlink()
        (repo / ".env").write_text("x\n")
        (repo / "infra" / "certs").mkdir()
        (repo / "infra" / "certs" / "server.key").write_text("x\n")
        (repo / ".env").chmod(0o600)
        (repo / "infra" / "certs" / "server.key").chmod(0o600)
        (repo / "private").mkdir()
        (repo / "private" / "notes.txt").write_text("x\n")
        (repo / "private" / "notes.txt").chmod(0o644)
        refused = _script("infra/postgres/init.sql", cwd=repo)
        ran = subprocess.run(
            ["sh", "-c", REMEDY_COMMAND], cwd=repo, env=env, capture_output=True, text=True
        )
    finally:
        os.umask(old)

    def mode(rel: str) -> int:
        return (repo / rel).stat().st_mode & 0o777

    shown_mode = {0o077: "-rw-------", 0o027: "-rw-r-----"}[umask]
    assert refused.returncode == 1
    assert refused.stdout == _refusal("infra/postgres/init.sql", shown_mode) + REMEDY
    assert "docs/gone.md" in ran.stderr, ran.stderr  # chmod said what it could not do

    assert mode("infra/postgres/init.sql") == 0o644
    assert mode("services/svc/app/main.py") == 0o644
    assert mode("odd dir/with space.txt") == 0o644
    assert mode("scripts/run.sh") == 0o755
    for directory in ("infra", "infra/postgres", "services", "services/svc/app", "scripts"):
        assert mode(directory) == 0o755, directory
    assert mode("odd dir") == 0o755
    assert mode("docs") == 0o755  # opened although chmod failed on the file it held
    untouched = 0o777 & ~umask
    assert mode(".env") == 0o600
    assert mode("infra/certs/server.key") == 0o600
    assert mode("infra/certs") == untouched  # untracked, though inside a tracked one
    assert mode("private") == untouched
    assert mode("private/notes.txt") == 0o644
    assert mode(".") == untouched
    assert mode(".git") == untouched  # the remedy leaves the repository alone
    assert _script("infra/postgres/init.sql", cwd=repo).returncode == 0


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
