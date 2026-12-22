"""The AI eval suite's one hook: it addresses a running stack (HERD_BASE_URL)."""

import pytest

# The suite takes its address from this module, whose import puts `.env` in the
# environment; imported here so the hook judges the address the suite will read.
import tests.integration.conftest  # noqa: F401
from tests._stack_aim import refuse_half_aimed_run


def pytest_configure(config: pytest.Config) -> None:
    """Refuse a run whose addresses name different stacks (tests/_stack_aim.py)."""
    refuse_half_aimed_run("ai_eval")
