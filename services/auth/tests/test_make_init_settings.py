"""Auth loads the `.env` that `make init` writes (issue #1310), no stack needed.

scripts/init_env.py runs through its real command line on a copy of `.env.example` in
a temporary directory; the file is read with python-dotenv, the auth service's
environment block in docker-compose.yml is interpolated with it the way compose does
(`${NAME}`, `${NAME:-default}`, `${NAME-default}`), and auth's own Settings load from
that environment. Then the seeded superadmin values pass the rules the seed holds
them to (registration's password rule and the seed's email verdict), so the account
the printed password belongs to is one the first start creates. The script's own
rules and the compose rendering are tests/unit/test_make_init.py.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import yaml
from app.config import Settings
from app.schemas.auth import registration_refusal_code, superadmin_seed_email_verdict
from dotenv import dotenv_values
from sqlalchemy.engine import make_url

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


def test_auth_settings_load_from_the_generated_file(tmp_path, monkeypatch):
    values = generated_env(tmp_path)
    for key, value in compose_environment("auth", values).items():
        monkeypatch.setenv(key, value)
    loaded = Settings()
    assert loaded.secret_key == values["AUTH_SECRET_KEY"]
    assert loaded.internal_api_token == values["INTERNAL_API_TOKEN"]
    url = make_url(loaded.database_url)
    assert (url.username, url.password, url.database) == (
        values["POSTGRES_USER"],
        values["POSTGRES_PASSWORD"],
        values["POSTGRES_DB"],
    )


def test_the_generated_superadmin_seed_passes_the_rules_the_seed_applies(tmp_path, monkeypatch):
    values = generated_env(tmp_path)
    for key, value in compose_environment("auth", values).items():
        monkeypatch.setenv(key, value)
    loaded = Settings()
    assert all((loaded.superadmin_email, loaded.superadmin_username, loaded.superadmin_password))
    assert registration_refusal_code(loaded.superadmin_password.strip()) is None
    stored, refusal = superadmin_seed_email_verdict(loaded.superadmin_email.strip())
    assert refusal is None
    assert stored == loaded.superadmin_email
