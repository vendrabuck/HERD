"""The secrets service loads the `.env` that `make init` writes (issue #1310), no stack
needed.

scripts/init_env.py runs through its real command line on a copy of `.env.example` in
a temporary directory; the file is read with python-dotenv, the secrets service's
environment block in docker-compose.yml (the base file, what `make prod` reads) is
interpolated with it the way compose does, and the service's own Settings load from
that environment. The key-encryption key then decodes through `load_kek`, the check
the service runs before it serves, and the access-token secret through the settings'
own validation. The script's own rules are tests/unit/test_make_init.py.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import yaml
from app.config import Settings
from app.services.crypto import KEK_BYTES, load_kek
from dotenv import dotenv_values

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "init_env.py"
EXAMPLE = REPO / ".env.example"
COMPOSE = REPO / "docker-compose.yml"
_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?)-([^}]*))?\}")


def generated_env(tmp_path: Path) -> dict[str, str]:
    env_file = tmp_path / ".env"
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--env-file", str(env_file), "--example", str(EXAMPLE)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return {k: v or "" for k, v in dotenv_values(env_file).items()}


def compose_environment(service: str, values: dict[str, str]) -> dict[str, str]:
    block = yaml.safe_load(COMPOSE.read_text())["services"][service]["environment"]

    def substitute(match: re.Match) -> str:
        name, colon, default = match.groups()
        if default is None:
            return values.get(name, "")
        if colon:
            return values.get(name) or default
        return values[name] if name in values else default

    return {key: _REFERENCE.sub(substitute, str(value)) for key, value in block.items()}


def test_the_secrets_service_boots_its_key_material_from_the_generated_file(tmp_path, monkeypatch):
    values = generated_env(tmp_path)
    for key, value in compose_environment("secrets", values).items():
        monkeypatch.setenv(key, value)
    loaded = Settings()
    assert loaded.secrets_kek == values["SECRETS_KEK"]
    assert len(load_kek(loaded.secrets_kek)) == KEK_BYTES
    assert loaded.secret_key == values["AUTH_SECRET_KEY"]
    assert loaded.internal_api_token == values["INTERNAL_API_TOKEN"]
