"""Shared helpers for AI-feature integration tests.

Kept out of conftest.py because pytest treats conftest as fixture-only and
module-style imports of conftest are ambiguous across the repo (multiple
conftest.py files on sys.path). Plain Python module is unambiguous.

The stacks that decide a result (the gates, CI's integration job, the nightly) run
the ai-orchestrator on the scripted AI mock (issue #1408): COMPOSE_FILE names
docker-compose.ai-mock.yml, whose literal AI settings outrank `.env`. On such a
stack the settings a test expects are read from that file, not from the
environment, and the mock's scripted answers are read from infra/ai-mock/ai_mock.py
itself, so the tests and the stack cannot disagree.
"""

import functools
import importlib.util
import os
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
AI_MOCK_COMPOSE_FILE = "docker-compose.ai-mock.yml"
AI_MOCK_MODULE = REPO_ROOT / "infra" / "ai-mock" / "ai_mock.py"

AI_MOCK_REQUIRED_REASON = (
    "runs on the AI mock stack only (COMPOSE_FILE naming docker-compose.ai-mock.yml: "
    "make master, make everything, CI's integration job, the nightly); this stack's "
    "provider is whatever .env names"
)
REAL_MODEL_REASON = (
    "judges a real model's own choices; the AI mock stack answers from a script, so "
    "this runs only in the opt-in `make test-integration-ai` against a real provider"
)


def ai_mock_active() -> bool:
    """Whether the stack under test runs on the AI mock: COMPOSE_FILE (from the
    environment, or the repo-root .env conftest loads) names the mock's compose file,
    exactly as docker compose reads it."""
    separator = os.environ.get("COMPOSE_PATH_SEPARATOR") or os.pathsep
    files = [f for f in os.environ.get("COMPOSE_FILE", "").split(separator) if f.strip()]
    return any(Path(f.strip()).name == AI_MOCK_COMPOSE_FILE for f in files)


@functools.cache
def ai_mock_settings() -> dict[str, str]:
    """The ai-orchestrator environment docker-compose.ai-mock.yml fixes, as strings."""
    data = yaml.safe_load((REPO_ROOT / AI_MOCK_COMPOSE_FILE).read_text())
    environment = data["services"]["ai-orchestrator"]["environment"]
    return {str(k): "" if v is None else str(v) for k, v in environment.items()}


@functools.cache
def ai_mock_module():
    """infra/ai-mock/ai_mock.py, loaded by path: its scripted answers and constants."""
    spec = importlib.util.spec_from_file_location("herd_ai_mock_for_stack_tests", AI_MOCK_MODULE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def stack_ai_setting(name: str) -> str:
    """An AI setting as the stack's ai-orchestrator was started with it: the mock
    file's literal on the AI mock stack, otherwise the environment (with the repo-root
    .env conftest loads), the same precedence docker compose applies."""
    if ai_mock_active():
        settings = ai_mock_settings()
        if name in settings:
            return settings[name]
    return os.getenv(name, "")


def stack_flag(name: str) -> bool:
    return stack_ai_setting(name).strip().lower() in {"1", "true", "yes"}


def ai_provider_configured() -> bool:
    """Mirror of the orchestrator's ai_is_configured() resolution.

    Anthropic is configured when EITHER AI_API_KEY OR AI_BASE_URL is set: a
    local Anthropic-compatible endpoint (e.g. vLLM) needs only a base URL,
    while the hosted API needs a key. openai_compat needs only AI_BASE_URL.
    Reads the settings through stack_ai_setting, so the AI mock stack's literal
    values win over the environment, as they do in the container.
    """
    provider = (stack_ai_setting("AI_PROVIDER").strip() or "anthropic").lower()
    if provider == "anthropic":
        key = stack_ai_setting("AI_API_KEY").strip()
        base_url = stack_ai_setting("AI_BASE_URL").strip()
        return bool(key or base_url)
    if provider == "openai_compat":
        return bool(stack_ai_setting("AI_BASE_URL").strip())
    return False


def require_ai_mock() -> None:
    """Skip unless the stack runs on the AI mock; for the deterministic AI tests."""
    if not ai_mock_active():
        pytest.skip(AI_MOCK_REQUIRED_REASON)


def skip_on_ai_mock() -> None:
    """Skip on the AI mock stack; for the tests that judge a real model's choices."""
    if ai_mock_active():
        pytest.skip(REAL_MODEL_REASON)
