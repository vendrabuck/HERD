"""Static pin: every schema-owning service upgrades its schema at start (issue #1349).

A service brings its schema to its build's Alembic head inside its lifespan, through
`herd_common.schema_init.create_all_and_stamp(..., migrate=...)`, so uvicorn answers
nothing, the compose healthcheck's `/health` included, until the schema is at the
head. That holds only if each link below is in place, so a thirteenth service, or an
edit to one of the eleven, cannot drop one silently.

What is checked, without a stack or Docker (YAML, Python ASTs, and Dockerfile text):

- the schema-owning services are DERIVED, twice, and must agree: the services of
  `docker-compose.yml` whose `environment` sets `DB_SCHEMA`, and the directories
  `services/*` holding a `migrations/env.py`. `config` (no database) and `common` (no
  container) are in neither, with no special case;
- each such compose service sets `DB_MIGRATE_ON_START` to exactly
  `${DB_MIGRATE_ON_START:-true}` (on by default; the operator's opt-out is `.env`);
- its compose healthcheck's `test` asks for `/health`; the base file gives it no
  `command`, and its Dockerfile's `CMD` starts `uvicorn app.main:app`; a `command` in
  `docker-compose.override.yml` starts `uvicorn app.main:app` too (so the lifespan
  that holds the upgrade is what runs before `/health` can answer);
- its `app/main.py` holds exactly one call of `create_all_and_stamp`, inside an
  `async def lifespan`, passing `service="<the compose service name>"` and
  `migrate=settings.db_migrate_on_start`;
- its `migrations/env.py` sets `sqlalchemy.url` to
  `alembic_config_value(settings.database_url)`, the escape Alembic's ConfigParser
  needs for a percent-encoded URL.

The detector tests at the bottom feed each check a broken input that must be
reported and an honest variation that must pass.

Limits. Not seen: whether the lifespan reaches the call (an early `return` or a
branch around it), what `settings.db_migrate_on_start` resolves to at run time (an
`.env` or config.json value), compose files outside this repository or passed with
`-f`, an override file other than `docker-compose.override.yml`, an `entrypoint`
that runs something before the `CMD`, and whether the healthcheck's probe reaches the
service's own port.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICES_DIR = REPO_ROOT / "services"
BASE = REPO_ROOT / "docker-compose.yml"
OVERRIDE = REPO_ROOT / "docker-compose.override.yml"
KNOB = "DB_MIGRATE_ON_START"
KNOB_VALUE = "${DB_MIGRATE_ON_START:-true}"
SETTING = "settings.db_migrate_on_start"
URL_VALUE = "alembic_config_value(settings.database_url)"
_UVICORN = re.compile(r"^uvicorn\s+app\.main:app(\s|$)")


def compose_schema_services(services: dict) -> set[str]:
    """Compose services whose environment sets DB_SCHEMA."""
    found = set()
    for name, spec in services.items():
        environment = (spec or {}).get("environment") or {}
        if isinstance(environment, dict) and "DB_SCHEMA" in environment:
            found.add(name)
        elif isinstance(environment, list) and any(
            str(item).split("=", 1)[0] == "DB_SCHEMA" for item in environment
        ):
            found.add(name)
    return found


def chain_services(services_dir: Path = SERVICES_DIR) -> set[str]:
    """Service directories that hold an Alembic environment."""
    return {path.parent.parent.name for path in services_dir.glob("*/migrations/env.py")}


def _command_text(command) -> str:
    if command is None:
        return ""
    return command if isinstance(command, str) else " ".join(str(word) for word in command)


def compose_problems(name: str, spec: dict, override_spec: dict | None) -> list[str]:
    problems = []
    environment = spec.get("environment") or {}
    value = environment.get(KNOB) if isinstance(environment, dict) else None
    if value != KNOB_VALUE:
        problems.append(f"service {name}: {KNOB} is {value!r}, expected {KNOB_VALUE!r}")
    test = _command_text((spec.get("healthcheck") or {}).get("test"))
    if "/health" not in test:
        problems.append(f"service {name}: the healthcheck does not ask for /health ({test!r})")
    if spec.get("command") is not None:
        problems.append(
            f"service {name}: docker-compose.yml sets a command; the image CMD must run"
        )
    override_command = (override_spec or {}).get("command")
    if override_command is not None and not _UVICORN.match(_command_text(override_command)):
        problems.append(
            f"service {name}: docker-compose.override.yml's command does not start "
            f"uvicorn app.main:app ({_command_text(override_command)!r})"
        )
    return problems


def dockerfile_problems(name: str, dockerfile_text: str) -> list[str]:
    commands = [line for line in dockerfile_text.splitlines() if line.startswith("CMD")]
    if not commands:
        return [f"service {name}: its Dockerfile has no CMD"]
    last = commands[-1][len("CMD") :].strip()
    try:
        words = ast.literal_eval(last) if last.startswith("[") else last.split()
    except (ValueError, SyntaxError):
        return [f"service {name}: its Dockerfile CMD is not readable ({last!r})"]
    if not _UVICORN.match(" ".join(words)):
        return [f"service {name}: its Dockerfile CMD does not start uvicorn app.main:app"]
    return []


def _keyword(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def main_problems(name: str, source: str) -> list[str]:
    tree = ast.parse(source)
    calls: list[tuple[ast.Call, str | None]] = []

    def visit(node: ast.AST, function: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            inner = function
            if isinstance(child, ast.AsyncFunctionDef | ast.FunctionDef):
                inner = (
                    child.name if isinstance(child, ast.AsyncFunctionDef) else f"def {child.name}"
                )
            if isinstance(child, ast.Call):
                func = child.func
                called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if called == "create_all_and_stamp":
                    calls.append((child, function))
            visit(child, inner)

    visit(tree, None)
    if len(calls) != 1:
        return [f"service {name}: app/main.py calls create_all_and_stamp {len(calls)} times"]
    call, function = calls[0]
    problems = []
    if function != "lifespan":
        problems.append(f"service {name}: create_all_and_stamp is called outside async lifespan")
    service = _keyword(call, "service")
    if not (isinstance(service, ast.Constant) and service.value == name):
        problems.append(f'service {name}: the call does not pass service="{name}"')
    migrate = _keyword(call, "migrate")
    if migrate is None or ast.unparse(migrate) != SETTING:
        shown = ast.unparse(migrate) if migrate is not None else None
        problems.append(f"service {name}: the call passes migrate={shown}, expected {SETTING}")
    return problems


def env_py_problems(name: str, source: str) -> list[str]:
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", None) == "set_main_option"
            and len(node.args) == 2
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "sqlalchemy.url"
        ):
            if ast.unparse(node.args[1]) == URL_VALUE:
                return []
            shown = ast.unparse(node.args[1])
            return [f"service {name}: migrations/env.py sets sqlalchemy.url to {shown}"]
    return [f"service {name}: migrations/env.py never sets sqlalchemy.url"]


def _base_services() -> dict:
    return yaml.safe_load(BASE.read_text())["services"]


def _override_services() -> dict:
    return yaml.safe_load(OVERRIDE.read_text()).get("services") or {}


# -- The real tree --------------------------------------------------------------------


def test_the_schema_owning_services_agree_between_compose_and_the_chains():
    from_compose = compose_schema_services(_base_services())
    from_chains = chain_services()
    assert from_compose == from_chains, (
        f"in compose only: {sorted(from_compose - from_chains)}; "
        f"with a chain only: {sorted(from_chains - from_compose)}"
    )
    assert len(from_compose) == 11
    assert "config" not in from_compose and "common" not in from_chains


def test_every_schema_owning_service_is_wired_for_the_upgrade_at_start():
    base, override = _base_services(), _override_services()
    problems = []
    for name in sorted(compose_schema_services(base)):
        directory = SERVICES_DIR / name
        problems += compose_problems(name, base[name], override.get(name))
        problems += dockerfile_problems(name, (directory / "Dockerfile").read_text())
        problems += main_problems(name, (directory / "app" / "main.py").read_text())
        problems += env_py_problems(name, (directory / "migrations" / "env.py").read_text())
    assert not problems, "\n".join(problems)


# -- The detectors, in both directions ------------------------------------------------

_GOOD_SPEC = {
    "environment": {"DB_SCHEMA": "acl", KNOB: KNOB_VALUE},
    "healthcheck": {"test": ["CMD-SHELL", "python -c \"urlopen('http://localhost:8000/health')\""]},
}

_GOOD_MAIN = """
@asynccontextmanager
async def lifespan(app):
    await create_all_and_stamp(
        engine, Base.metadata, schema=settings.db_schema, script_location=here,
        service="acl", migrate=settings.db_migrate_on_start,
    )
    yield
"""


def test_compose_detector_reports_a_missing_or_wrong_knob_and_accepts_the_right_one():
    assert compose_problems("acl", _GOOD_SPEC, None) == []
    for value in (None, "${DB_MIGRATE_ON_START:-false}", "${OTHER:-true}", "true"):
        environment = {"DB_SCHEMA": "acl"} | ({KNOB: value} if value else {})
        problems = compose_problems("acl", {**_GOOD_SPEC, "environment": environment}, None)
        assert len(problems) == 1 and KNOB in problems[0], value


def test_compose_detector_reports_a_command_or_a_probe_that_skips_the_lifespan():
    assert compose_problems("acl", {**_GOOD_SPEC, "command": "sleep 1"}, None)
    assert compose_problems("acl", {**_GOOD_SPEC, "healthcheck": {"test": "true"}}, None)
    assert compose_problems("acl", _GOOD_SPEC, {"command": "python -m http.server 8000"})
    reload = {"command": "uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload"}
    assert compose_problems("acl", _GOOD_SPEC, reload) == []


def test_dockerfile_detector():
    assert dockerfile_problems("acl", 'CMD ["uvicorn", "app.main:app", "--port", "8000"]\n') == []
    assert dockerfile_problems("acl", 'CMD ["python", "-m", "http.server"]\n')
    assert dockerfile_problems("acl", "FROM python\n")


def test_main_detector_reports_each_broken_call_and_accepts_an_honest_reorder():
    assert main_problems("acl", _GOOD_MAIN) == []
    reordered = _GOOD_MAIN.replace(
        'service="acl", migrate=settings.db_migrate_on_start,',
        'migrate=settings.db_migrate_on_start, log=logger, service="acl",',
    )
    assert main_problems("acl", reordered) == []
    broken = {
        "no migrate": _GOOD_MAIN.replace("migrate=settings.db_migrate_on_start,", ""),
        "literal migrate": _GOOD_MAIN.replace("settings.db_migrate_on_start", "True"),
        "wrong service": _GOOD_MAIN.replace('service="acl"', 'service="auth"'),
        "outside lifespan": _GOOD_MAIN.replace("async def lifespan", "async def startup"),
        "no call": "async def lifespan(app):\n    yield\n",
        "two calls": _GOOD_MAIN + _GOOD_MAIN.replace("lifespan", "lifespan_two"),
    }
    for label, source in broken.items():
        assert main_problems("acl", source), label


def test_env_py_detector():
    good = 'config.set_main_option("sqlalchemy.url", alembic_config_value(settings.database_url))\n'
    assert env_py_problems("acl", good) == []
    assert env_py_problems(
        "acl", 'config.set_main_option("sqlalchemy.url", settings.database_url)\n'
    )
    assert env_py_problems("acl", "config = context.config\n")


def test_the_derivation_sees_a_new_service_on_either_side(tmp_path):
    (tmp_path / "newsvc" / "migrations").mkdir(parents=True)
    (tmp_path / "newsvc" / "migrations" / "env.py").write_text("")
    (tmp_path / "config" / "app").mkdir(parents=True)
    assert chain_services(tmp_path) == {"newsvc"}
    services = {
        "newsvc": {"environment": ["DB_SCHEMA=newsvc"]},
        "config": {"environment": {"POSTGRES_DB": "herd"}},
    }
    assert compose_schema_services(services) == {"newsvc"}
