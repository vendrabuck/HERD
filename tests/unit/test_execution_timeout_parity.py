"""Static pin: ai-orchestrator reads execution's configure bound from the same
variable, with the same default, as execution itself (issue #2042, AI-COMMIT-16).

A commit's configuration push (services/ai-orchestrator/app/services/committer.py,
`configure_push_timeout`) waits for execution's answer up to
`settings.execution_timeout_seconds` plus a margin. Execution bounds a configure's
driver call by its own `execution_timeout_seconds` (services/execution/app/config.py),
read from `EXECUTION_TIMEOUT_SECONDS`. If the two services read different variables or
start from different defaults, an operator who raises execution's bound leaves the push
waiting for the old one, and a configure still running is cut off as `unknown` far more
often than it should be.

No import of either service package (both name their package `app`): each config.py
is read with `ast`, and docker-compose.yml as YAML. Pinned: both Settings classes
declare `execution_timeout_seconds` with the same literal default, and both services'
base compose environment blocks pass it as exactly `${EXECUTION_TIMEOUT_SECONDS:-N}`
with that same N. Limits: a default computed by an expression, or set through `Field`,
is refused as unreadable rather than evaluated; the override file and `.env` are not
read (test_compose_settings_wiring.py's limits).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
FIELD = "execution_timeout_seconds"
VARIABLE = "EXECUTION_TIMEOUT_SECONDS"
SERVICES = ("execution", "ai-orchestrator")


def _settings_default(service: str) -> int:
    tree = ast.parse((REPO_ROOT / "services" / service / "app" / "config.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "Settings":
            for item in node.body:
                if (
                    isinstance(item, ast.AnnAssign)
                    and isinstance(item.target, ast.Name)
                    and item.target.id == FIELD
                ):
                    assert isinstance(item.value, ast.Constant), (
                        f"{service}: {FIELD} default is not a literal"
                    )
                    return item.value.value
    raise AssertionError(f"{service}: Settings declares no {FIELD}")


def _compose_default(service: str) -> int:
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    value = compose["services"][service]["environment"].get(VARIABLE)
    assert value is not None, f"{service}: docker-compose.yml does not pass {VARIABLE}"
    match = re.fullmatch(r"\$\{" + VARIABLE + r":-(\d+)\}", str(value))
    assert match, f"{service}: {VARIABLE} is {value!r}, not ${{{VARIABLE}:-N}}"
    return int(match.group(1))


def test_both_services_default_the_configure_bound_alike():
    defaults = {service: _settings_default(service) for service in SERVICES}
    assert defaults["execution"] == defaults["ai-orchestrator"], defaults


def test_both_services_read_the_same_variable_with_the_same_compose_default():
    defaults = {service: _compose_default(service) for service in SERVICES}
    assert defaults["execution"] == defaults["ai-orchestrator"] == _settings_default("execution"), (
        defaults
    )
