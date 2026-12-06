"""Every environment the project ships bootstraps and saves (OPS-CONFIG-36).

The save's rules and the first-boot bootstrap's refuse values; a default the project
ships must never be one of them, or a fresh install keeps the login page gated, or its
first save is refused for a value nobody typed. These tests build each shipped
environment from the files themselves (nothing is copied from them):

- `.env.example` filled by `scripts/init_env.py`, the script behind `make init`, read
  back with that script's own parser of what compose reads from `.env`, under the
  files `make up` (docker-compose.yml and docker-compose.override.yml) and `make prod`
  (docker-compose.yml alone) use;
- only the variables docker-compose.yml interpolates with no default (its required
  keys), every other setting at the compose default, under the same two file sets;
- the `.env` each workflow under `.github/workflows/` writes with `cat > .env <<EOF`,
  with that job's own environment and its COMPOSE_FILE;
- every other tracked compose file (the ai-mock, stack, and test-lab files) layered on
  the `make up` files with the `make init` `.env`.

For each, the config container's environment is what compose would give it
(`${VAR}`, `${VAR:-default}`, `${VAR-default}`, and `$$` are rendered; any other `$`
form fails the test, so a new form is taught here rather than misread). The bootstrap
must write `config.json` from it, the page's read must answer it, and sending that
read straight back as a save must be accepted. The schema settings every other HERD
service's container receives (its environment key, or the name the services rename a
schema key to) must pass the save's rules too.

Limits: compose's merge is read as a per-key merge of `environment` mappings (the
`!override` and `!reset` tags are read as plain values), and an `env_file` is not
read (no compose file uses one for a HERD service).
"""

import importlib.util
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml
from app import config_store
from app.config_schema import SCHEMA_KEYS
from app.config_store import bootstrap_from_env, load_config, setting_problems
from app.main import app
from httpx import ASGITransport, AsyncClient

CFG_PASSWORD = "test-config-pass"
SERVICES_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = SERVICES_DIR.parent
BASE_FILE = "docker-compose.yml"
OVERRIDE_FILE = "docker-compose.override.yml"
UP_FILES = (BASE_FILE, OVERRIDE_FILE)
PROD_FILES = (BASE_FILE,)
HERD_SERVICES = frozenset(p.parent.parent.name for p in SERVICES_DIR.glob("*/app/main.py"))
# A container key the services rename a schema key to, to that schema key.
RENAMED_FROM = {v: k for k, v in config_store.SERVICE_KEY_RENAMES.items()}


def _load_init_env():
    spec = importlib.util.spec_from_file_location(
        "herd_init_env", REPO_ROOT / "scripts" / "init_env.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


INIT_ENV = _load_init_env()


def read_dot_env(text: str) -> dict[str, str]:
    """What compose reads from a `.env` text, by init_env.py's own reader."""
    slots = INIT_ENV.find_slots(INIT_ENV.split_lines(text))
    assert not [k for k, s in slots.items() if s.doubt], "a .env line compose reads in doubt"
    return {key: slot.text for key, slot in slots.items()}


# --- compose ---


class _Loader(yaml.SafeLoader):
    """Reads compose's `!override` and `!reset` tags as their plain values."""


for _tag in ("!override", "!reset"):
    _Loader.add_constructor(
        _tag,
        lambda loader, node: (
            loader.construct_mapping(node, deep=True)
            if isinstance(node, yaml.MappingNode)
            else loader.construct_sequence(node, deep=True)
            if isinstance(node, yaml.SequenceNode)
            else loader.construct_scalar(node)
        ),
    )


def _compose(name: str) -> dict:
    return yaml.load((REPO_ROOT / name).read_text(), Loader=_Loader) or {}


def _tracked_compose_files() -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"], capture_output=True, check=True
    ).stdout.decode()
    pattern = re.compile(r"(docker-)?compose[\w.-]*\.ya?ml")
    return sorted(p for p in out.split("\0") if p and pattern.fullmatch(Path(p).name))


def _environment(block: dict) -> dict:
    environment = (block or {}).get("environment") or {}
    if isinstance(environment, list):
        environment = dict(e.split("=", 1) if "=" in e else (e, None) for e in environment)
    return environment


def merged_environments(files) -> dict[str, dict]:
    """Each service's `environment`, merged key by key over `files` in order."""
    merged: dict[str, dict] = {}
    for name in files:
        for service, block in (_compose(name).get("services") or {}).items():
            merged.setdefault(service, {}).update(_environment(block))
    return merged


_SUBSTITUTION = re.compile(
    r"\$\$|\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:(?P<op>:-|-)(?P<default>[^}$]*))?\}"
)


def render(value, variables: dict[str, str]) -> str | None:
    """The text compose gives a container for one `environment` value."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    value = str(value)
    leftover = _SUBSTITUTION.sub("", value)
    assert "$" not in leftover, f"a compose substitution this test does not read: {value!r}"

    def substitute(match: re.Match) -> str:
        if match.group(0) == "$$":
            return "$"
        given = variables.get(match.group("name"))
        if match.group("op") == ":-":
            return given if given else match.group("default")
        if match.group("op") == "-":
            return match.group("default") if given is None else given
        return given or ""

    return _SUBSTITUTION.sub(substitute, value)


def schema_settings(environment: dict, variables: dict[str, str]) -> dict[str, str]:
    """The schema settings a container receives, by schema key, rendered."""
    out = {}
    for key, value in environment.items():
        schema_key = RENAMED_FROM.get(key, key)
        rendered = render(value, variables)
        if schema_key in SCHEMA_KEYS and rendered is not None:
            out[schema_key] = rendered
    return out


# --- the shipped environments ---


def make_init_dot_env() -> dict[str, str]:
    """.env.example filled as `make init` fills it, read as compose reads it."""
    makefile = (REPO_ROOT / "Makefile").read_text()
    recipe = re.search(r"^init:.*\n\t(.*)$", makefile, re.MULTILINE)
    assert recipe and recipe.group(1).endswith(
        "scripts/init_env.py --env-file .env --example .env.example"
    ), "make init no longer runs the script this test runs"
    with tempfile.TemporaryDirectory() as tmp:
        env_file = Path(tmp) / ".env"
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                str(REPO_ROOT / "scripts" / "init_env.py"),
                "--env-file",
                str(env_file),
                "--example",
                str(REPO_ROOT / ".env.example"),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        return read_dot_env(env_file.read_text())


def required_only_dot_env() -> dict[str, str]:
    """A value for each variable docker-compose.yml interpolates with no default."""
    text = (REPO_ROOT / BASE_FILE).read_text()
    names = sorted(set(re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", text)))
    assert "AUTH_SECRET_KEY" in names and "INTERNAL_API_TOKEN" in names, names
    return {name: secrets.token_hex(32) for name in names}


_OPENSSL_HEX = re.compile(r"\$\(openssl rand -hex (\d+)\)")


def workflow_dot_envs() -> list[tuple[str, dict[str, str], tuple[str, ...]]]:
    """Each `.env` a workflow job writes, with its job's environment and files."""
    found = []
    for path in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
        workflow = yaml.safe_load(path.read_text())
        for job_name, job in workflow["jobs"].items():
            job_env = {k: str(v) for k, v in (job.get("env") or {}).items()}
            for step in job.get("steps") or []:
                match = re.search(r"cat > \.env <<EOF\n(.*?)\n\s*EOF", step.get("run") or "", re.S)
                if not match:
                    continue
                body = _OPENSSL_HEX.sub(lambda m: secrets.token_hex(int(m.group(1))), match[1])
                assert "$" not in body, f"{path.name} {job_name}: a .env line this test cannot read"
                files = tuple(job_env.get("COMPOSE_FILE", ":".join(UP_FILES)).split(":"))
                found.append((f"{path.name}:{job_name}", {**read_dot_env(body), **job_env}, files))
    return found


def _scenarios():
    init_env = make_init_dot_env()
    required = required_only_dot_env()
    scenarios = [
        ("make init, make up", init_env, UP_FILES),
        ("make init, make prod", init_env, PROD_FILES),
        ("required keys only, make up", required, UP_FILES),
        ("required keys only, make prod", required, PROD_FILES),
    ]
    workflows = workflow_dot_envs()
    assert {name.split(":")[0] for name, _, _ in workflows} >= {"ci.yml", "nightly.yml"}
    scenarios += workflows
    for name in _tracked_compose_files():
        if name not in UP_FILES:
            scenarios.append((f"make init, make up, {name}", init_env, (*UP_FILES, name)))
    return scenarios


SCENARIOS = _scenarios()


def test_every_overlay_is_a_scenario():
    layered = {files[-1] for _, _, files in SCENARIOS}
    expected = {
        "docker-compose.ai-mock.yml",
        "docker-compose.stack.yml",
        "infra/ldap-test/docker-compose.yml",
        "infra/nos-test/docker-compose.yml",
        "infra/oidc-test/docker-compose.yml",
    }
    assert expected <= layered


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        resp = await c.post("/login", json={"password": CFG_PASSWORD})
        c.headers["Authorization"] = f"Bearer {resp.json()['token']}"
        yield c


@pytest.mark.parametrize(
    ("variables", "files"),
    [(variables, files) for _, variables, files in SCENARIOS],
    ids=[name for name, _, _ in SCENARIOS],
)
async def test_a_shipped_environment_bootstraps_and_its_first_save_is_accepted(
    monkeypatch, client, variables, files
):
    environments = merged_environments(files)
    config_env = schema_settings(environments["config"], variables)
    assert "AUTH_SECRET_KEY" in config_env and "INTERNAL_API_TOKEN" in config_env
    for key, value in config_env.items():
        monkeypatch.setenv(key, value)
    assert bootstrap_from_env() is True
    assert load_config() == {k: v for k, v in config_env.items() if v.strip()}
    read = await client.get("/settings")
    assert read.status_code == 200, read.text
    resp = await client.put("/settings", json={"values": read.json()["values"]})
    assert resp.status_code == 200, resp.text
    assert load_config() == {k: v for k, v in config_env.items() if v.strip()}


@pytest.mark.parametrize(
    ("variables", "files"),
    [(variables, files) for _, variables, files in SCENARIOS],
    ids=[name for name, _, _ in SCENARIOS],
)
def test_every_schema_setting_a_service_receives_passes_the_saves_rules(variables, files):
    environments = merged_environments(files)
    config_env = schema_settings(environments["config"], variables)
    judged = 0
    for service in sorted(HERD_SERVICES & set(environments)):
        received = schema_settings(environments[service], variables)
        judged += len(received)
        problems = setting_problems({**config_env, **received}, config_env)
        assert problems == [], (service, problems)
    assert judged > len(config_env), "the test judged no service but config"


def test_the_overlays_settings_are_judged():
    """The ai-mock file's settings reach the judge: the scenario is not vacuous."""
    received = schema_settings(
        merged_environments((*UP_FILES, "docker-compose.ai-mock.yml"))["ai-orchestrator"], {}
    )
    assert {"AI_PROVIDER", "AI_BASE_URL", "AI_MODEL"} <= set(received)


def test_the_renderer_reads_compose_substitutions():
    variables = {"SET": "v", "EMPTY": ""}
    assert render("${SET}", variables) == "v"
    assert render("${UNSET}", variables) == ""
    assert render("${EMPTY:-d}", variables) == "d"
    assert render("${EMPTY-d}", variables) == ""
    assert render("${UNSET-d}", variables) == "d"
    assert render("a$$b", variables) == "a$b"
    assert render(True, variables) == "true"
    assert render(5, variables) == "5"
    with pytest.raises(AssertionError):
        render("${SET:?x}", variables)
    with pytest.raises(AssertionError):
        render("$SET", variables)
