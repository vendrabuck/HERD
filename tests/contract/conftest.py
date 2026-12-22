"""The contract suite's one hook: it addresses a running stack (HERD_BASE_URL)."""

import pytest

from tests._stack_aim import refuse_half_aimed_run


def pytest_configure(config: pytest.Config) -> None:
    """Refuse a run whose addresses name different stacks (tests/_stack_aim.py)."""
    refuse_half_aimed_run("contract")
