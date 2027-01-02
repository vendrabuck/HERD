"""Compose capacity pins: bounded container logs and a database pool budget (issue #1352).

Two settings that `make prod` used to leave at defaults:

- Container logs. Without a `logging:` block every container used the Docker
  daemon's default json-file driver with no size limit, so a long-running install
  grew its logs until the disk (shared with Postgres) filled. Every service in every
  compose file now carries `logging: *default-logging`, the `x-logging` anchor at the
  top of its file: json-file, `max-size: "10m"`, `max-file: "5"`.
- Database connections. Each of the eleven database services builds its engine
  through `herd_common.database.make_database`, which opens at most `pool_size +
  max_overflow` connections per process; SQLAlchemy's defaults (5 + 10) gave
  11 x 15 = 165 against Postgres' default `max_connections` of 100. The pool is now
  set explicitly from `DB_POOL_SIZE` and `DB_MAX_OVERFLOW` (defaults 5 and 10,
  SQLAlchemy's own) and Postgres runs with `-c max_connections=200`, so the defaults
  need 11 x 15 = 165.
- Connections outside the pools (issue #2175). The outbox relay's `LISTEN` in
  execution, inventory, and reservations, execution's wiring pass locks, auth's LDAP
  sync lock, and the Postgres health check each open connections that no pool counts:
  8 with one replica of each service, so 173 in all.

What is checked, without a stack or Docker (YAML and Python ASTs only):

- every service of every compose file `tests/unit/test_image_pins.py` discovers (the
  tracked files through `git ls-files`, a filesystem walk only as a fallback) has a
  `logging` mapping equal to the one above, after YAML anchors resolve; a service in
  `docker-compose.override.yml` that `docker-compose.yml` also defines is covered by
  the base file's block, since compose merges the two;
- in `docker-compose.yml`, every service whose environment sets `DATABASE_URL` sets
  `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, and `DB_POOL_PRE_PING` as `${VAR:-default}`, and
  the sum over those services of the two size defaults, plus the connections outside
  the pools of one replica of each service (`OUTSIDE_POOL_SITES`) and one for each
  compose health check that names `psql` or `pg_isready`, is at most the
  `max_connections` the postgres service's `command` passes. The last `-c
  max_connections=<n>` counts, as Postgres takes it; any other spelling (`-N`,
  `--max_connections`, one inside a shell command, a variable) is refused, not read;
- those services are exactly the folders `services/*/app/database.py`, by name, so a
  second compose service that runs an existing service's image is refused;
- computed from those defaults and those counts, docs/ENV_VARS.md states
  `<services> x (<size> + <overflow>) = <total>`, `<total> + <outside> = <sum>`, and
  `<max_connections> - <sum> = <headroom>`; docs/OPERATIONS.md states the same three,
  the sums with one and two extra replicas, and the `DB_MAX_OVERFLOW` that fits two
  (when that is below the default); the comment in docker-compose.yml states the second
  and the headroom; .env.example states the first and the number outside the pools and
  sets the same two pool sizes. Both documents say that one extra replica of any service
  fits and no two do, which must be true, and each row of the OPERATIONS table that ends
  in `fits` or `over` must be right. So a changed default or count fails until the text
  follows;
- every place where code opens, or starts something that opens, a connection outside
  its pool is listed. A place is a function that names one of `OPENERS` (the
  SQLAlchemy engine constructors and `NullPool`, `make_database`, and the HERD helpers
  that open such a connection or lead to one) or imports one of `DRIVER_MODULES` (the
  Postgres drivers) or `alembic.command`. In `services/*/app` and each `migrations/env.py`
  the places must be exactly `OUTSIDE_POOL_SITES` (counted) and `per_service_sites`
  (the pool itself, and the start of a service, which the sums leave out on purpose);
  in `herd_common` exactly `HERD_COMMON_SITES`. A new place, a second use in a listed
  function, and a listed place that is gone each fail. A function listed as counted at
  its callers must itself be in `OPENERS`, so that its callers are places;
- not places, because they open nothing: an import of a driver's exception module
  (`asyncpg.exceptions`, `psycopg.errors`, in any import form), the body of an
  `if TYPE_CHECKING:`, and a class named, alone or in a tuple, as the second argument
  of `isinstance` or `issubclass`. An exception class imported from the driver itself
  (`from asyncpg import UniqueViolationError`) is refused: import it from the exception
  module;
- no service of any compose file but the postgres service and those that set
  `DATABASE_URL` in docker-compose.yml has, in its `environment`, `command`, or
  `entrypoint`, a Postgres URL, `postgres:<port>`, `PGHOST`, `POSTGRES_HOST`, or
  `POSTGRES_PASSWORD` (an exporter would);
- every `services/*/app/database.py` calls `make_database` with
  `pool_size=settings.db_pool_size`, `max_overflow=settings.db_max_overflow`, and
  `pool_pre_ping=settings.db_pool_pre_ping`.

Limits:

- not seen: a value an operator sets in `.env`, a pool setting or a `max_connections` in
  a compose file other than docker-compose.yml (the budget is computed from that file's
  defaults only) or in the postgres service's `entrypoint`, and more than one replica or
  process of a service (the budget counts one of each: a `scale:`, a `deploy.replicas`,
  or a `--workers` added to a compose file passes; only the documented sums cover more
  replicas);
- not seen: a compose service that reaches Postgres by a bare host name (`DB_HOST:
  postgres`, `pg_dump -h postgres`) or through an `env_file`;
- not seen: a health check that times out. Docker then kills its shell and can leave its
  client connected, so more than the one connection counted for it can be open;
- not seen: how many connections one listed place opens at a time. The numbers in
  `OUTSIDE_POOL_SITES` are read from the code by a person, so a listed function that is
  started twice, or run in several tasks at once, passes;
- not seen: an opener reached by a name built at run time (`getattr`, `importlib`),
  through a third-party library that is not in the lists, by a program the service
  starts (`psql`), in a migration revision, or in a service's code outside `app/`
  and `migrations/env.py`; a
  connection made below the engine (`engine.sync_engine.dialect.connect`), a second pool
  made from it (`engine.pool.recreate()`), and a pooled connection that is detached; and a
  caller of a listed function, unless the function is itself in `OPENERS`;
- taken from a person: what `HERD_COMMON_SITES` says of a place, and a 0 with the words
  `opens nothing` in `OUTSIDE_POOL_SITES`;
- counted although it may open nothing: a `run_outbox_relay` call without `engine=`
  or with `OUTBOX_WAKE_ON_WRITE=false`, and auth's lock outside `AUTH_METHOD=ldap`;
- not in the sums: the one or two connections a service holds beyond its pool while it
  creates or upgrades its schema at start (its pool then holds one, so fewer in all
  than its share at the default pools), and connections from psql, `make migrate`,
  `pg_dump`, or test harnesses;
- not seen: a logging block set through `docker compose -f` files outside the
  repository, and a daemon-level `log-opts`;
- not judged: whether 10 MB times 5 suits a given host's disk, or whether 200 suits its
  memory.
"""

from __future__ import annotations

import ast
import re
import shlex
from collections import Counter

import pytest
import yaml

from tests.unit.test_compose_ports import ReplacedMapping, _load_compose_text
from tests.unit.test_image_pins import REPO_ROOT, compose_files

EXPECTED_LOGGING = {"driver": "json-file", "options": {"max-size": "10m", "max-file": "5"}}
BASE = REPO_ROOT / "docker-compose.yml"
OVERRIDE = REPO_ROOT / "docker-compose.override.yml"
POOL_VARIABLES = ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_PRE_PING")

# Names that open a connection outside a service's pool, or start or lead to something
# that does. SQLAlchemy's first, then HERD's.
OPENERS = frozenset(
    {
        "create_engine",
        "create_async_engine",
        "engine_from_config",
        "async_engine_from_config",
        "create_pool_from_url",
        "create_async_pool_from_url",
        "NullPool",
        "make_database",
        "dedicated_connection",
        "_dedicated_engine",
        "run_outbox_relay",
        "_listen_for_wakeups",
        "create_all_and_stamp",
        "_schema_lock",
        "_alembic_upgrade_head",
        "wiring_pass_slot",
        "_replica_pass_lock",
    }
)
# Importing one of these is a place of its own, whatever is then called on it, except for
# its module of exception classes (_HARMLESS), which opens nothing.
# `alembic.command` runs env.py, which opens a connection; the rest of alembic does not.
DRIVER_MODULES = frozenset({"asyncpg", "psycopg", "psycopg2", "psycopg_pool", "pg8000"})
_HARMLESS = frozenset({"exceptions", "errors"})

# How a place that adds no connection of its own is listed: AT_CALLERS for a step on the
# way to one, whose function is in OPENERS, or OPENS_NOTHING.
AT_CALLERS = "counted at its callers"
OPENS_NOTHING = "opens nothing"
_CONSUMER = "app/services/nats_consumer.py"
# Per service, each place that opens connections outside the pool while the service
# runs: (file, function, name) to (what for, the most that place adds per replica).
# Execution's lock is opened in _replica_pass_lock, once for each of the two passes that
# can run at once, so the two passes carry the count and the steps below them none.
OUTSIDE_POOL_SITES = {
    "auth": {
        (
            "app/services/ldap_sync_service.py",
            "_SyncSlot.__aenter__",
            "dedicated_connection",
        ): ("LDAP sync lock", 1),
    },
    "execution": {
        ("app/main.py", "start_outbox_relay", "run_outbox_relay"): ("outbox listener", 1),
        (_CONSUMER, "handle_wiring_changed", "wiring_pass_slot"): ("consumer's pass lock", 1),
        (_CONSUMER, "reconcile_lagging_wiring", "wiring_pass_slot"): ("sweep's pass lock", 1),
        # A manual retry's, one at a time; the tick's turn shares the sweep's, which follows it.
        ("app/services/vlan_define_retry.py", "drive_owed_defines", "wiring_pass_slot"): (
            "manual retry's pass lock",
            1,
        ),
        (_CONSUMER, "wiring_pass_slot", "_replica_pass_lock"): (AT_CALLERS, 0),
        (_CONSUMER, "_replica_pass_lock", "dedicated_connection"): (AT_CALLERS, 0),
    },
    "inventory": {("app/main.py", "lifespan", "run_outbox_relay"): ("outbox listener", 1)},
    "reservations": {("app/main.py", "lifespan", "run_outbox_relay"): ("outbox listener", 1)},
}
# Every place in herd_common, and how the budget treats it.
HERD_COMMON_SITES = {
    ("database.py", "make_database", "create_async_engine"): "the pool",
    ("advisory_lock.py", "dedicated_connection", "_dedicated_engine"): "counted at its callers",
    ("advisory_lock.py", "_dedicated_engine", "create_async_engine"): "counted at its callers",
    ("advisory_lock.py", "_dedicated_engine", "NullPool"): "counted at its callers",
    ("outbox.py", "run_outbox_relay", "_listen_for_wakeups"): "counted at its callers",
    ("outbox.py", "_listen_for_wakeups", "asyncpg"): "counted at its callers",
    ("schema_init.py", "create_all_and_stamp", "_schema_lock"): "at start only",
    ("schema_init.py", "_schema_lock", "create_async_engine"): "at start only",
    ("schema_init.py", "_schema_lock", "NullPool"): "at start only",
    ("schema_init.py", "_upgrade", "_alembic_upgrade_head"): "at start only",
    ("schema_init.py", "_alembic_upgrade_head", "alembic.command"): "at start only",
    ("pg_live_suite.py", "_probe_once._probe", "create_async_engine"): "test suites only",
    ("pg_live_suite.py", "scratch_schema", "create_async_engine"): "test suites only",
}
_DEFAULTED = re.compile(r"\$\{(?P<var>[A-Z_]+):-(?P<default>[^}$]*)\}")


def logging_problems(services: dict, covered: set[str] = frozenset()) -> list[str]:
    """A problem for each service whose logging block is not EXPECTED_LOGGING. A
    `covered` service (one the base file defines, seen from an override file) keeps
    the base's block when it gives none; one that gives a block, or that a merge tag
    (`!reset`, `!override`) replaces whole, is judged like any other."""
    problems = []
    for name, spec in services.items():
        if (
            name in covered
            and not isinstance(spec, ReplacedMapping)
            and "logging" not in (spec or {})
        ):
            continue
        logging = (spec or {}).get("logging")
        if logging != EXPECTED_LOGGING:
            problems.append(
                f"service {name}: logging is {logging!r}, expected {EXPECTED_LOGGING!r}"
            )
    return problems


def _max_connections(command) -> int | None:
    """The `-c max_connections=<n>` a postgres command passes, the last one as Postgres
    takes it. None when there is none, or when any word sets it in another spelling."""
    words = shlex.split(command) if isinstance(command, str) else [str(w) for w in command or []]
    found = None
    after_c = False
    for word in words:
        m = re.fullmatch(r"max_connections=([1-9]\d*)", word)
        if after_c and m:
            found = int(m.group(1))
        elif re.search(r"max[-_]connections", word, re.IGNORECASE):
            return None
        elif not after_c and re.match(r"-[A-Za-z]*N", word):
            return None
        after_c = word == "-c" and not after_c
    return found


def outside_pool(service: str) -> int:
    """The most connections one replica of a service opens outside its pool at a time."""
    return sum(most for _, most in OUTSIDE_POOL_SITES.get(service, {}).values())


def health_check_clients(services: dict) -> int:
    """How many compose health checks log in to Postgres: one connection each, since a
    check runs one client after the other. A check that times out can leave its client
    behind; that one is not counted."""
    tests = [((spec or {}).get("healthcheck") or {}).get("test") for spec in services.values()]
    return sum(1 for test in tests if re.search(r"\b(psql|pg_isready)\b", str(test or "")))


def pool_budget(services: dict) -> tuple[list[str], int, int, int | None, list[str]]:
    """(database services, summed size defaults, connections outside the pools,
    max_connections, problems)."""
    problems = []
    names = []
    total = 0
    for name, spec in services.items():
        environment = (spec or {}).get("environment") or {}
        if not isinstance(environment, dict) or "DATABASE_URL" not in environment:
            continue
        names.append(name)
        for variable in POOL_VARIABLES:
            m = _DEFAULTED.fullmatch(str(environment.get(variable, "")))
            if not m or m.group("var") != variable:
                problems.append(f"service {name}: {variable} must be ${{{variable}:-<default>}}")
                continue
            if variable != "DB_POOL_PRE_PING":
                total += int(m.group("default"))
    outside = sum(outside_pool(name) for name in names) + health_check_clients(services)
    limit = _max_connections((services.get("postgres") or {}).get("command"))
    if limit is None:
        problems.append(
            "the postgres service's command passes no max_connections, or in a spelling this "
            "guard does not read: pass it as `-c max_connections=<n>` and in no other way"
        )
    elif total + outside > limit:
        problems.append(
            f"{len(names)} database services can open {total} connections with the "
            f"compose defaults, and {outside} more are opened outside their pools, over "
            f"max_connections={limit}"
        )
    return names, total, outside, limit, problems


def documented_sums(services: int, size: int, overflow: int, outside: int, limit: int) -> list[str]:
    """The sums docs/OPERATIONS.md states, for `services` database services with pools
    of size + overflow and `outside` connections beyond them: one replica of each, the
    share of an extra replica, one and two extra replicas, and, when it is below
    `overflow`, the largest DB_MAX_OVERFLOW that fits two extra replicas of whichever
    service opens the most outside its pool."""
    pool = size + overflow
    execution, auth = outside_pool("execution"), outside_pool("auth")
    base = services * pool + outside
    a, b = pool + execution, pool + auth
    most = max(outside_pool(service) for service in OUTSIDE_POOL_SITES)
    fits = (limit - outside - 2 * most) // (services + 2) - size
    lowered = (services + 2) * (size + fits) + outside + 2 * most
    advice = [
        f"DB_MAX_OVERFLOW={fits}",
        f"{services + 2} x ({size} + {fits}) + {outside} + 2 x {most} = {lowered}",
    ]
    return [
        f"{services * pool} + {outside} = {base}",
        f"{limit} - {base} = {limit - base}",
        f"{pool} + {execution} = {a}",
        f"{pool} + {auth} = {b}",
        f"{base} + {a} = {base + a}",
        f"{base} + {b} = {base + b}",
        f"{base} + 2 x {pool} = {base + 2 * pool}",
        f"{base} + 2 x {b} = {base + 2 * b}",
        f"{base} + {a} + {b} = {base + a + b}",
        f"{base} + 2 x {a} = {base + 2 * a}",
        *(advice if fits < overflow else []),
    ]


def verdict_problems(text: str, limit: int) -> list[str]:
    """The table rows `| ... = <sum> | fits |` or `| ... = <sum> | over |` whose word is
    wrong for `limit`."""
    rows = re.findall(r"= (\d+) \| (fits|over) \|", text)
    return [
        f"{total} is not {word!r} against {limit}"
        for total, word in rows
        if (int(total) <= limit) != (word == "fits")
    ]


def _is_type_checking(test: ast.expr) -> bool:
    return getattr(test, "id", getattr(test, "attr", None)) == "TYPE_CHECKING"


class _Places(ast.NodeVisitor):
    def __init__(self) -> None:
        self.found: Counter[tuple[str, str]] = Counter()
        self.scope: list[str] = []
        # Drivers whose name is bound only by `import <driver>.exceptions`: that import is
        # no place, but any other use of the name is one.
        self.bound: set[str] = set()

    def _add(self, name: str) -> None:
        self.found[(".".join(self.scope) or "<module>", name)] += 1

    def _scoped(self, node) -> None:
        # A decorator, a default, and a base class run in the scope around the body.
        for part in ast.iter_child_nodes(node):
            if part not in node.body:
                self.visit(part)
        self.scope.append(node.name)
        for part in node.body:
            self.visit(part)
        self.scope.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scoped

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in OPENERS or node.id in self.bound:
            self._add(node.id)

    def visit_If(self, node: ast.If) -> None:
        # The body of `if TYPE_CHECKING:` never runs.
        for part in node.orelse if _is_type_checking(node.test) else ast.iter_child_nodes(node):
            self.visit(part)

    def visit_Call(self, node: ast.Call) -> None:
        # A class that isinstance or issubclass compares with is named, not called.
        asks = getattr(node.func, "id", None) in ("isinstance", "issubclass")
        for part in ast.iter_child_nodes(node):
            if asks and part in node.args[1:2]:
                self._visit_classes(part)
            else:
                self.visit(part)

    def _visit_classes(self, node: ast.expr) -> None:
        if isinstance(node, ast.Tuple):
            for part in node.elts:
                self._visit_classes(part)
        elif not isinstance(getattr(node, "value", node), ast.Name):
            self.visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if getattr(node.value, "id", None) in self.bound and node.attr in _HARMLESS:
            return
        if node.attr in OPENERS:
            self._add(node.attr)
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            driver, _, rest = alias.name.partition(".")
            if alias.name == "alembic.command":
                self._add(alias.name)
            elif driver in DRIVER_MODULES and rest not in _HARMLESS:
                self._add(driver)
            elif driver in DRIVER_MODULES and alias.asname is None:
                self.bound.add(driver)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        driver, _, rest = (node.module or "").partition(".")
        harmless = rest in _HARMLESS or (not rest and {a.name for a in node.names} <= _HARMLESS)
        if not node.level and driver in DRIVER_MODULES and not harmless:
            self._add(driver)
        for alias in node.names:
            if (node.module, alias.name) == ("alembic", "command"):
                self._add("alembic.command")
            # Under its own name an import opens nothing and its use is the place;
            # under another name the use would go unseen, so the import is the place.
            if alias.name in OPENERS and alias.asname not in (None, alias.name):
                self._add(alias.name)


def connection_places(source: str) -> Counter[tuple[str, str]]:
    """(function, name) of each place in Python source that names one of OPENERS or
    imports one of DRIVER_MODULES, with how often. Code only: a comment, a string, and
    the definition of an opener are not places."""
    places = _Places()
    places.visit(ast.parse(source))
    return places.found


def per_service_sites() -> list[tuple[str, str, str]]:
    """The places each of the eleven database services has: its pool, and its start."""
    return [
        ("app/database.py", "<module>", "make_database"),
        ("app/main.py", "lifespan", "create_all_and_stamp"),
        ("migrations/env.py", "run_async_migrations", "async_engine_from_config"),
        ("migrations/env.py", "run_async_migrations", "NullPool"),
    ]


def site_problems(where: str, found: Counter, listed: Counter) -> list[str]:
    """A problem for each place found more often, or less often, than it is listed."""
    return [
        f"{where}/{file}: {function} names {name} {found[site]} time(s), listed {listed[site]}"
        for site in sorted(found | listed)
        if found[site] != listed[site]
        for file, function, name in [site]
    ]


_POSTGRES_ADDRESS = re.compile(
    r"postgres(ql)?(\+\w+)?://|\bpostgres:\d+|\bPGHOST\b|\bPOSTGRES_(PASSWORD|HOST)\b"
)


def uncounted_clients(services: dict, counted: set[str]) -> list[str]:
    """The services outside `counted` whose environment, command, or entrypoint names a
    Postgres address or login."""
    return [
        name
        for name, spec in services.items()
        if name not in counted
        and _POSTGRES_ADDRESS.search(
            str([(spec or {}).get(key) for key in ("environment", "command", "entrypoint")])
        )
    ]


def caller_problems(where: str, sites: dict[tuple[str, str, str], str]) -> list[str]:
    """A problem for each function listed as counted at its callers that OPENERS does not
    name: nothing would look at its callers."""
    return [
        f"{where}/{file}: {function} is listed as {AT_CALLERS!r}, so OPENERS must name it"
        for (file, function, _), how in sites.items()
        if how == AT_CALLERS and function.rpartition(".")[2] not in OPENERS
    ]


HOW_TO_LIST = f"""the places that open connections outside a pool and the lists here differ.
- A new connection: list its place in OUTSIDE_POOL_SITES with how many it adds, then follow
  test_docs_state_the_budget_the_compose_defaults_give in the documents.
- A renamed or moved function: change its key and keep its number; the documents stay as
  they are. If the function is in OPENERS, change its name there too.
- A new helper that opens one for its callers: put its name in OPENERS, list its place as
  {AT_CALLERS!r} (in HERD_COMMON_SITES, or in OUTSIDE_POOL_SITES with 0), and list each caller.
- A place that opens nothing: list it in OUTSIDE_POOL_SITES with ({OPENS_NOTHING!r}, 0).
- A service's own app/database.py, its call of create_all_and_stamp, and its
  migrations/env.py: per_service_sites.
"""


def test_every_compose_service_rotates_its_logs():
    base_services = set(yaml.safe_load(BASE.read_text())["services"])
    problems = []
    for path in compose_files():
        # Compose's merge tags (`ports: !override` in docker-compose.stack.yml) read
        # as their plain values; plain safe_load raises on them.
        services = _load_compose_text(path.read_text()).get("services") or {}
        covered = base_services if path == OVERRIDE else set()
        problems += [
            f"{path.relative_to(REPO_ROOT)}: {p}" for p in logging_problems(services, covered)
        ]
    assert not problems, "\n".join(problems)


def test_database_pools_fit_within_postgres_max_connections():
    services = yaml.safe_load(BASE.read_text())["services"]
    names, _, _, _, problems = pool_budget(services)
    assert not problems, "\n".join(problems)
    folders = {path.parents[1].name for path in (REPO_ROOT / "services").glob("*/app/database.py")}
    assert set(names) == folders, (
        "the compose services with a DATABASE_URL and the folders services/*/app/database.py "
        f"differ: {sorted(set(names) ^ folders)}. A second service on an existing image has no "
        "folder: the budget would count none of its connections outside its pool, so count "
        "them in pool_budget first"
    )


def test_docs_state_the_budget_the_compose_defaults_give():
    services = yaml.safe_load(BASE.read_text())["services"]
    names, total, outside, limit, _ = pool_budget(services)
    pairs = {
        tuple(
            int(_DEFAULTED.fullmatch(str(services[n]["environment"][v])).group("default"))
            for v in ("DB_POOL_SIZE", "DB_MAX_OVERFLOW")
        )
        for n in names
    }
    assert len(pairs) == 1, f"the database services use different pool defaults: {pairs}"
    ((size, overflow),) = pairs
    product = f"{len(names)} x ({size} + {overflow}) = {total}"
    env_vars = (REPO_ROOT / "docs" / "ENV_VARS.md").read_text()
    operations = (REPO_ROOT / "docs" / "OPERATIONS.md").read_text()
    example = (REPO_ROOT / ".env.example").read_text()
    sums = documented_sums(len(names), size, overflow, outside, limit)
    base = total + outside
    sizes = [f"\nDB_POOL_SIZE={size}\n", f"\nDB_MAX_OVERFLOW={overflow}\n"]
    for name, text, expected in (
        ("docs/ENV_VARS.md", env_vars, [product, *sums[:2]]),
        ("docs/OPERATIONS.md", operations, [product, *sums, f"Against {limit}"]),
        ("docker-compose.yml", BASE.read_text(), [sums[0], f"{limit} leaves {limit - base}"]),
        (".env.example", example, [product, f"the {outside} opened", *sizes]),
    ):
        missing = [s for s in expected if s not in text]
        assert not missing, f"{name} must state {missing}"
    assert not verdict_problems(operations, limit)
    pool = size + overflow
    most = max(outside_pool(name) for name in names)
    assert base + pool + most <= limit < base + 2 * pool, (
        "one extra replica of any service no longer fits, or two of some service now do: "
        "correct that sentence in both documents, and this check"
    )
    assert "one extra replica of any service fits and no two do" in env_vars
    assert "one extra replica of any service fits and no two do" in operations


def test_every_connection_outside_a_pool_is_listed():
    root = REPO_ROOT / "services"
    problems = []
    for database in sorted(root.glob("*/app/database.py")):
        service = database.parents[1]
        found: Counter = Counter()
        for path in [*service.glob("app/**/*.py"), service / "migrations" / "env.py"]:
            for (function, name), times in connection_places(path.read_text()).items():
                found[(path.relative_to(service).as_posix(), function, name)] += times
        listed = Counter([*per_service_sites(), *OUTSIDE_POOL_SITES.get(service.name, {})])
        problems += site_problems(service.name, found, listed)
    common = root / "common" / "herd_common"
    found = Counter()
    for path in common.rglob("*.py"):
        for (function, name), times in connection_places(path.read_text()).items():
            found[(path.relative_to(common).as_posix(), function, name)] += times
    problems += site_problems("herd_common", found, Counter(list(HERD_COMMON_SITES)))
    problems += caller_problems("herd_common", HERD_COMMON_SITES)
    for service, sites in OUTSIDE_POOL_SITES.items():
        problems += caller_problems(service, {site: what for site, (what, _) in sites.items()})
        problems += [
            f"{service}: {site} adds 0, so it is {AT_CALLERS!r} or {OPENS_NOTHING!r}, not {what!r}"
            for site, (what, most) in sites.items()
            if (most == 0) != (what in (AT_CALLERS, OPENS_NOTHING))
        ]
    assert not problems, HOW_TO_LIST + "\n".join(problems)


def test_services_without_a_database_open_no_connection():
    root = REPO_ROOT / "services"
    found = {
        path.relative_to(root).as_posix(): dict(places)
        for service in root.iterdir()
        if service.name != "common" and not (service / "app" / "database.py").exists()
        for path in service.glob("app/**/*.py")
        if (places := connection_places(path.read_text()))
    }
    assert not found


def test_no_other_compose_service_is_a_postgres_client():
    base = yaml.safe_load(BASE.read_text())["services"]
    counted = {"postgres", *pool_budget(base)[0]}
    for path in compose_files():
        services = _load_compose_text(path.read_text()).get("services") or {}
        clients = uncounted_clients(services, counted)
        assert not clients, f"{path.name}: {clients} reach Postgres and are not in the budget"


def test_uncounted_clients_reads_an_exporter_and_not_a_mention():
    url = "postgresql://u:p@postgres:5432/d?sslmode=disable"
    services = {
        "exporter": {"environment": {"DATA_SOURCE_NAME": url}},
        "listed-form": {"environment": [f"DATABASE_URL={url}"]},
        "by-command": {"command": ["pgbouncer", "--host", "postgres:5432"]},
        "by-parts": {"environment": {"PGHOST": "postgres"}},
        "waits-only": {"depends_on": {"postgres": {}}, "environment": {"NOTE": "not postgres"}},
        "counted": {"environment": {"DATABASE_URL": url}},
        "empty": None,
    }
    assert uncounted_clients(services, {"counted"}) == [
        "exporter",
        "listed-form",
        "by-command",
        "by-parts",
    ]


@pytest.mark.parametrize(
    ("source", "places"),
    [
        # Each kind of connection outside a pool.
        (
            "async def f():\n    advisory_lock.dedicated_connection(e)",
            {("f", "dedicated_connection")},
        ),
        ("def f():\n    run_outbox_relay(s, n, M, engine=e)", {("f", "run_outbox_relay")}),
        ("e = create_async_engine(u)", {("<module>", "create_async_engine")}),
        ("class C:\n    def f(self):\n        sa.create_engine(u)", {("C.f", "create_engine")}),
        ("def f():\n    g(poolclass=pool.NullPool)", {("f", "NullPool")}),
        ("def f():\n    import asyncpg\n    asyncpg.connect()", {("f", "asyncpg")}),
        ("from asyncpg import connect", {("<module>", "asyncpg")}),
        ("import psycopg.rows as r", {("<module>", "psycopg")}),
        ("from alembic import command", {("<module>", "alembic.command")}),
        ("import alembic.command", {("<module>", "alembic.command")}),
        # Ways around the plain call.
        ("from m import dedicated_connection as d", {("<module>", "dedicated_connection")}),
        ("alias = dedicated_connection", {("<module>", "dedicated_connection")}),
        (
            "@wrap(NullPool)\ndef f(a=create_engine): pass",
            {("<module>", "NullPool"), ("<module>", "create_engine")},
        ),
        # What an exception import binds is still the driver.
        ("import asyncpg.exceptions\nasyncpg.connect()", {("<module>", "asyncpg")}),
        ("import asyncpg.exceptions\nx = asyncpg", {("<module>", "asyncpg")}),
        ("from asyncpg import exceptions, connect", {("<module>", "asyncpg")}),
        # The parts of a type check and of an isinstance call that do run.
        ("if not TYPE_CHECKING:\n    import asyncpg", {("<module>", "asyncpg")}),
        ("if TYPE_CHECKING:\n    pass\nelse:\n    import asyncpg", {("<module>", "asyncpg")}),
        ("isinstance(create_engine(u), Engine)", {("<module>", "create_engine")}),
        ("isinstance(p, (A, type(create_engine(u))))", {("<module>", "create_engine")}),
        ("isinstance(p, (A, (create_engine(u),)))", {("<module>", "create_engine")}),
        ("isinstance(p, create_engine(u).cls)", {("<module>", "create_engine")}),
        # Nothing opened.
        ("isinstance(e.pool, NullPool)", set()),
        ("isinstance(e.pool, (pool.NullPool, QueuePool))", set()),
        ("if TYPE_CHECKING:\n    from asyncpg import Connection", set()),
        ("if typing.TYPE_CHECKING:\n    import asyncpg", set()),
        ("import asyncpg.exceptions\nasyncpg.exceptions.PostgresError", set()),
        ("import psycopg.errors as e\ne.UniqueViolation", set()),
        ("from asyncpg import exceptions", set()),
        ("from psycopg import errors", set()),
        ("from m import dedicated_connection", set()),
        ('def dedicated_connection():\n    "NullPool"  # asyncpg', set()),
        ("from asyncpg.exceptions import UniqueViolationError", set()),
        ("from psycopg.errors import UniqueViolation", set()),
        ("from .asyncpg import x", set()),
        ("from alembic import context", set()),
        ("async def f():\n    await engine.connect()", set()),
    ],
)
def test_connection_places_reads_code_and_not_text(source, places):
    assert set(connection_places(source)) == places


def test_site_problems_names_a_new_a_repeated_and_a_missing_place():
    kept, new, twice, gone = (("a.py", f, "NullPool") for f in ("kept", "new", "twice", "gone"))
    found = Counter([kept, new, twice, twice])
    assert site_problems("svc", found, Counter([kept, twice, gone])) == [
        "svc/a.py: gone names NullPool 0 time(s), listed 1",
        "svc/a.py: new names NullPool 1 time(s), listed 0",
        "svc/a.py: twice names NullPool 2 time(s), listed 1",
    ]


def test_caller_problems_wants_a_helper_counted_at_its_callers_in_openers():
    sites = {
        ("a.py", "dedicated_connection", "NullPool"): AT_CALLERS,
        ("a.py", "wrapper", "dedicated_connection"): AT_CALLERS,
        ("a.py", "at_start", "NullPool"): "at start only",
    }
    assert caller_problems("herd_common", sites) == [
        f"herd_common/a.py: wrapper is listed as {AT_CALLERS!r}, so OPENERS must name it"
    ]


@pytest.mark.parametrize(
    ("command", "limit"),
    [
        (["postgres", "-c", "max_connections=200"], 200),
        ("postgres -c 'max_connections=200'", 200),
        # The last one wins, whichever is larger.
        (["postgres", "-c", "max_connections=200", "-c", "max_connections=100"], 100),
        (["postgres", "-c", "max_connections=100", "-c", "max_connections=200"], 200),
        # Other settings do not matter, `N` in a value included.
        (["postgres", "-c", "max_connections=200", "-c", "timezone=GMT-N", "-B", "1GB"], 200),
        (["postgres", "-c", "max_connections=200", "-c", "-N"], 200),
        # Not read, so refused.
        (["postgres", "-c", "max_connections=200", "-N", "100"], None),
        (["postgres", "-c", "max_connections=200", "-N100"], None),
        (["postgres", "-c", "max_connections=200", "-FN", "100"], None),
        (["postgres", "-c", "max_connections=200", "--max_connections=100"], None),
        (["postgres", "-c", "max_connections=200", "--max-connections=100"], None),
        (["postgres", "-c", "max_connections=200", "-cmax_connections=100"], None),
        (["postgres", "-c", "max_connections=200", "-c", "MAX_CONNECTIONS=100"], None),
        (["postgres", "-c", "max_connections=200", "-c", "max_connections=0x64"], None),
        (["postgres", "-c", "max_connections=${PG_MAX:-100}"], None),
        (["sh", "-c", "exec postgres -c max_connections=200"], None),
        (["postgres"], None),
        (None, None),
    ],
)
def test_max_connections_reads_the_last_plain_setting_and_refuses_other_spellings(command, limit):
    assert _max_connections(command) == limit


def test_verdict_problems_names_each_row_whose_word_is_wrong():
    rows = "| a | 1 + 1 = 200 | fits |\n| b | 2 = 201 | over |\n"
    assert verdict_problems(rows, 200) == []
    assert verdict_problems(rows, 201) == ["201 is not 'over' against 201"]
    assert verdict_problems(rows, 199) == ["200 is not 'fits' against 199"]


def test_health_check_clients_counts_each_check_that_logs_in():
    services = {
        "postgres": {"healthcheck": {"test": ["CMD-SHELL", "pg_isready -q || exit 1; psql -c x"]}},
        "other": {"healthcheck": {"test": "pg_isready -h postgres"}},
        "web": {"healthcheck": {"test": ["CMD", "wget", "http://localhost/"]}},
        "none": {"image": "x"},
        "empty": None,
    }
    assert health_check_clients(services) == 2


def test_documented_sums_count_each_extra_replica():
    assert documented_sums(11, 5, 10, 8, 200) == [
        "165 + 8 = 173",
        "200 - 173 = 27",
        "15 + 4 = 19",
        "15 + 1 = 16",
        "173 + 19 = 192",
        "173 + 16 = 189",
        "173 + 2 x 15 = 203",
        "173 + 2 x 16 = 205",
        "173 + 19 + 16 = 208",
        "173 + 2 x 19 = 211",
        "DB_MAX_OVERFLOW=9",
        "13 x (5 + 9) + 8 + 2 x 4 = 198",
    ]


def test_documented_sums_advise_a_lower_overflow_only_below_the_default(monkeypatch):
    def advice(limit, outside=8):
        sums = documented_sums(11, 5, 10, outside, limit)
        return [s for s in sums if "13 x" in s or "FLOW" in s]

    assert advice(210) == ["DB_MAX_OVERFLOW=9", "13 x (5 + 9) + 8 + 2 x 4 = 198"]
    assert advice(211) == []
    # The two extra replicas are of the service that opens the most, whichever it is.
    site = ("app/main.py", "lifespan", "run_outbox_relay")
    monkeypatch.setitem(OUTSIDE_POOL_SITES, "inventory", {site: ("listeners", 5)})
    assert advice(200, 11) == ["DB_MAX_OVERFLOW=8", "13 x (5 + 8) + 11 + 2 x 5 = 190"]


def test_every_service_passes_its_pool_settings_to_make_database():
    expected = {
        "pool_size": "settings.db_pool_size",
        "max_overflow": "settings.db_max_overflow",
        "pool_pre_ping": "settings.db_pool_pre_ping",
    }
    files = sorted((REPO_ROOT / "services").glob("*/app/database.py"))
    assert len(files) == 11
    problems = []
    for path in files:
        calls = [
            node
            for node in ast.walk(ast.parse(path.read_text()))
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "make_database"
        ]
        if len(calls) != 1:
            problems.append(f"{path.relative_to(REPO_ROOT)}: {len(calls)} make_database calls")
            continue
        passed = {k.arg: ast.unparse(k.value) for k in calls[0].keywords}
        if passed != expected:
            problems.append(
                f"{path.relative_to(REPO_ROOT)}: keywords {passed}, expected {expected}"
            )
    assert not problems, "\n".join(problems)


def test_logging_check_reports_a_missing_or_different_block():
    services = {
        "ok": {"logging": EXPECTED_LOGGING},
        "none": {"image": "x:1.2.3"},
        "bigger": {
            "logging": {"driver": "json-file", "options": {"max-size": "1g", "max-file": "5"}}
        },
        "inherited": {"environment": {"A": "1"}},
    }
    assert logging_problems(services, {"inherited"}) == [
        f"service none: logging is None, expected {EXPECTED_LOGGING!r}",
        "service bigger: logging is "
        f"{services['bigger']['logging']!r}, expected {EXPECTED_LOGGING!r}",
    ]


def test_pool_budget_check_sums_defaults_and_compares_with_max_connections():
    def service(size, overflow):
        return {
            "environment": {
                "DATABASE_URL": "postgresql+asyncpg://u:p@postgres:5432/d",
                "DB_POOL_SIZE": f"${{DB_POOL_SIZE:-{size}}}",
                "DB_MAX_OVERFLOW": f"${{DB_MAX_OVERFLOW:-{overflow}}}",
                "DB_POOL_PRE_PING": "${DB_POOL_PRE_PING:-true}",
            }
        }

    services = {
        "a": service(5, 5),
        "b": service(5, 10),
        "nodb": {"environment": {"X": "1"}},
        "postgres": {"command": ["postgres", "-c", "max_connections=30"]},
    }
    assert pool_budget(services) == (["a", "b"], 25, 0, 30, [])
    services["postgres"]["command"] = "postgres -c max_connections=20"
    assert pool_budget(services)[-1] == [
        "2 database services can open 25 connections with the compose defaults, "
        "and 0 more are opened outside their pools, over max_connections=20"
    ]
    services["postgres"]["command"] = "postgres -c max_connections=25"
    assert pool_budget(services)[-1] == []
    # The same pools under two names that open connections outside theirs, 4 and 1,
    # and a health check of Postgres, 1.
    services["execution"], services["auth"] = services.pop("a"), services.pop("b")
    services["postgres"]["healthcheck"] = {"test": ["CMD", "pg_isready"]}
    services["postgres"]["command"] = "postgres -c max_connections=30"
    assert pool_budget(services)[-1] == [
        "2 database services can open 25 connections with the compose defaults, "
        "and 6 more are opened outside their pools, over max_connections=30"
    ]
    services["postgres"]["command"] = "postgres -c max_connections=31"
    assert pool_budget(services) == (["execution", "auth"], 25, 6, 31, [])
    services["a"], services["b"] = services.pop("execution"), services.pop("auth")
    services["postgres"]["command"] = ["postgres"]
    (problem,) = pool_budget(services)[-1]
    assert problem.startswith("the postgres service's command passes no max_connections")
    services["b"]["environment"]["DB_MAX_OVERFLOW"] = "10"
    assert (
        "service b: DB_MAX_OVERFLOW must be ${DB_MAX_OVERFLOW:-<default>}"
        in pool_budget(services)[-1]
    )


def test_a_merge_tag_cannot_drop_a_covered_services_logging():
    """An override file's `logging: !reset null`, or a service it replaces whole
    without the block, removes the base's logging: judged, not skipped as covered. A
    replacement that carries the block passes; an untouched covered service is
    skipped as before."""
    text = (
        "services:\n"
        "  reset:\n    logging: !reset null\n"
        "  replaced: !override\n    image: x\n"
        "  emptied: !reset null\n"
        "  restated: !override\n"
        "    logging: {driver: json-file, options: {max-size: 10m, max-file: '5'}}\n"
        "  untouched:\n    environment: {A: '1'}\n"
    )
    services = _load_compose_text(text)["services"]
    problems = logging_problems(services, set(services))
    assert [p.split(":")[0] for p in problems] == [
        "service reset",
        "service replaced",
        "service emptied",
    ]
