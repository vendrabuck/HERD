"""A service judges a device configuration only through `herd_common.device_config`, on a
worker thread (CFG-SCHEMA-17).

`validate_device_config` and `validate_device_config_with_schema` are the ONE judgment of a
configuration, and a coroutine hands them to `judge_on_a_worker`. This guard holds a
caller added later to both. Pure AST, no
imports of the scanned code. Every `*.py` under `services/*/app/`, and every module of
`services/common/herd_common/` except `device_config.py` itself, may not hold:

- a call of one of the two validators, by its name or as an attribute
  (`validate_device_config(...)`, `device_config.validate_device_config(...)`). The way a
  service judges is to hand the function over: `await judge_on_a_worker(
  validate_device_config, ...)`, which is no call of it;
- an import of one of the two under another name (`import ... as`), which would hide a
  call from the first rule;
- an import of `jsonschema`, or of anything from it: `device_config.py` is the one module
  that judges with it.

Limits: a validator bound to another name by assignment, a plain function that takes one
as an argument and calls it, and `jsonschema` reached through `importlib` are not seen.
Tests, scripts, and drivers are not scanned.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICES = REPO_ROOT / "services"
JUDGE = SERVICES / "common" / "herd_common" / "device_config.py"
VALIDATORS = {"validate_device_config", "validate_device_config_with_schema"}


def _scanned() -> list[Path]:
    files = [*SERVICES.glob("*/app/**/*.py"), *JUDGE.parent.glob("**/*.py")]
    return sorted(path for path in files if path != JUDGE and "__pycache__" not in path.parts)


def _findings(source: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name in VALIDATORS:
                found.append(f"line {node.lineno}: calls {name}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "jsonschema":
                    found.append(f"line {node.lineno}: imports jsonschema")
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] == "jsonschema":
                found.append(f"line {node.lineno}: imports jsonschema")
            for alias in node.names:
                if alias.name in VALIDATORS and alias.asname not in (None, alias.name):
                    found.append(f"line {node.lineno}: imports {alias.name} as {alias.asname}")
    return found


def test_the_scan_reads_every_service_and_the_shared_package():
    files = _scanned()
    services = {path.parent.parent.name for path in SERVICES.glob("*/app/main.py")}
    assert {"inventory", "execution", "ai-orchestrator"} <= services
    for service in services:
        assert SERVICES / service / "app" / "main.py" in files
    assert JUDGE.exists()
    assert JUDGE.parent / "config_redaction.py" in files


def test_a_service_judges_a_configuration_only_on_a_worker():
    problems = [
        f"{path.relative_to(REPO_ROOT)}, {finding}"
        for path in _scanned()
        for finding in _findings(path.read_text(encoding="utf-8"))
    ]
    assert problems == []


@pytest.mark.parametrize("service", ["inventory", "execution", "ai-orchestrator"])
def test_the_services_that_judge_hand_a_validator_to_the_worker(service):
    """The rule above is met by judging that way, not by judging nothing."""
    handed = {
        getattr(node.args[0], "id", None)
        for path in (SERVICES / service / "app").glob("**/*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "judge_on_a_worker"
        and node.args
    }
    assert "validate_device_config" in handed
    assert handed <= VALIDATORS


@pytest.mark.parametrize(
    ("source", "count"),
    [
        ("validate_device_config('Management', c)", 1),
        ("device_config.validate_device_config_with_schema('Management', c, schema=s)", 1),
        ("from herd_common.device_config import validate_device_config as check", 1),
        ("import jsonschema", 1),
        ("import jsonschema.validators as v", 1),
        ("def f():\n    from jsonschema import Draft202012Validator", 1),
        ("from herd_common.device_config import validate_device_config", 0),
        ("async def f():\n    await judge_on_a_worker(validate_device_config, t, c)", 0),
        ("import json\nschema = CONFIG_SCHEMAS.get(t)", 0),
        ("validate_device_configs(c)", 0),
    ],
)
def test_the_scan_finds_each_refused_form_and_no_other(source, count):
    assert len(_findings(source)) == count
