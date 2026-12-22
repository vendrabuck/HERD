"""Fixtures shared by the NOS lab suites.

Nothing here runs at import: pytest imports this file whenever it collects
tests/nos_lab/, including a bare `uv run pytest` from the repo root.
"""

from __future__ import annotations

import pytest

from tests._stack_aim import refuse_half_aimed_run
from tests.nos_lab import _frr_daemons


def pytest_configure(config: pytest.Config) -> None:
    """Refuse a run whose addresses name different stacks (tests/_stack_aim.py)."""
    refuse_half_aimed_run("nos_lab")


@pytest.fixture(scope="session")
def frr_zebra_up() -> None:
    """Fail every test that uses this with "lab zebra is down: ..." when the FRR
    node is reachable and its zebra does not answer (issue #1837).

    Session-scoped, so zebra is asked once per run; pytest keeps the failure and
    reports it on every FRR test that asks for the fixture. Every FRR test under
    tests/nos_lab/ uses it and no SR Linux test does, which
    tests/unit/test_nos_lab_frr_health.py pins. tests/nos_lab/_frr_daemons.py has
    the probe and the exact messages.
    """
    reason = _frr_daemons.preflight_failure()
    if reason:
        pytest.fail(reason, pytrace=False)
