"""The values the config service and its neighbours must spell the same way.

- `DEVELOPMENT_DEFAULT` in `services/config/app/config_store.py` is the config password
  `docker-compose.override.yml` passes when CONFIG_ADMIN_PASSWORD is not set, and
  `docker-compose.yml` alone passes an empty value there: the config service judges a
  stored password record by that value (OPS-CONFIG-39), so the two may not drift.
- The sentence of `require_password_rotated`'s 403 in `services/config/app/main.py` is
  `CONFIG_CHANGE_FIRST_DETAIL` in `frontend/src/lib/errors.ts`, by which the page knows
  the refusal that leads to the change step (OPS-CONFIG-18).

Limits: the two Python files are read as syntax trees, not imported (every service's
package is named `app`), so only a module-level string assignment and a literal in the
named function are seen. The compose files are read as YAML, one environment entry of
the `config` service each, in list or mapping form.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
STORE = REPO / "services/config/app/config_store.py"
MAIN = REPO / "services/config/app/main.py"
ERRORS = REPO / "frontend/src/lib/errors.ts"
NAME = "CONFIG_ADMIN_PASSWORD"


def _config_entry(compose_file: str) -> str:
    services = yaml.safe_load((REPO / compose_file).read_text())["services"]
    environment = services["config"]["environment"]
    if isinstance(environment, list):
        environment = dict(entry.split("=", 1) for entry in environment)
    return environment[NAME]


def _default_of(substitution: str) -> str:
    match = re.fullmatch(r"\$\{" + NAME + r":-(.*)\}", substitution)
    assert match, f"{substitution!r} is not ${{{NAME}:-<default>}}"
    return match.group(1)


def _module_string(path: Path, name: str) -> str:
    values = [
        node.value.value
        for node in ast.parse(path.read_text()).body
        if isinstance(node, ast.Assign)
        and [t.id for t in node.targets if isinstance(t, ast.Name)] == [name]
        and isinstance(node.value, ast.Constant)
    ]
    assert len(values) == 1, f"{name} is assigned {len(values)} times in {path.name}"
    return values[0]


def test_the_store_and_the_dev_override_name_the_same_default():
    default = _module_string(STORE, "DEVELOPMENT_DEFAULT")
    assert default
    assert _default_of(_config_entry("docker-compose.override.yml")) == default


def test_the_base_compose_file_passes_no_default():
    assert _default_of(_config_entry("docker-compose.yml")) == ""


def test_the_page_knows_the_change_first_refusal_by_the_services_sentence():
    [gate] = [
        node
        for node in ast.parse(MAIN.read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name == "require_password_rotated"
    ]
    [raised] = [node for node in ast.walk(gate) if isinstance(node, ast.Raise)]
    [sentence] = [a.value for a in raised.exc.args if isinstance(a, ast.Constant)]
    [shown] = re.findall(r'CONFIG_CHANGE_FIRST_DETAIL =\s*"([^"]*)"', ERRORS.read_text())
    assert shown == sentence
