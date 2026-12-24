import os

import pytest
from herd_common import device_config

os.environ.setdefault(
    "SECRET_KEY", "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
)
os.environ.setdefault("ALGORITHM", "HS256")
os.environ.setdefault("CORS_ORIGINS", "")


def _still_clock() -> float:
    """A reading far along (2**30 seconds, exact): a deadline that is not counted
    from the start of the judgment or the read is already past."""
    return 2.0**30


@pytest.fixture(autouse=True)
def _schema_clocks_stand_still(monkeypatch):
    """Every judgment of a configuration in this suite reads a
    processor-time clock that stands still (`device_config._cpu_clock` and
    `_read_cpu_clock`), so no test's outcome depends on how fast the host runs: a
    judgment ends at its step budget, its cap on errors, or its cap on one match,
    never at a ceiling. A test of a ceiling patches one of the two names with a clock
    of its own; the fixture runs first, so the test's own clock is the one read."""
    monkeypatch.setattr(device_config, "_cpu_clock", _still_clock)
    monkeypatch.setattr(device_config, "_read_cpu_clock", _still_clock)
