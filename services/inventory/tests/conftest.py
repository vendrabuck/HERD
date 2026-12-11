"""Shared pytest configuration for services/inventory's test suite.

Several test modules (e.g. ``test_apply_scheduler.py``) build their own
in-memory SQLite engine and call ``Base.metadata.create_all`` in a
module-local fixture rather than going through the ASGI app. ``Base.metadata``
is populated purely as a side effect of importing a model's module, so a test
module that only imports the handful of model classes it exercises directly
can, when run in isolation, define a foreign key that targets a table whose
model class nothing has imported yet: SQLAlchemy raises
``sqlalchemy.exc.NoReferencedTableError`` at ``create_all`` time (issue #727).
The failure is import-order dependent, which is why the same file passes
inside the full suite, once some other, earlier-collected module happens to
have already imported the missing model.

Importing every module under ``app.models`` here, before pytest collects any
test module, registers every model class on the shared ``Base`` up front and
removes that ordering dependency. This walks the package directly rather than
trusting ``app.models.__init__`` to re-export every model: it currently does
not (it omits ``app.models.hypervisor``, the model #727 actually tripped
over), so relying on it here would reintroduce the same latent bug the moment
a new model module was added without also updating that ``__init__``.
"""

import importlib
import pkgutil

import app.models
import pytest
from herd_common import device_config


def _import_all_inventory_models() -> None:
    for module_info in pkgutil.iter_modules(app.models.__path__, prefix=f"{app.models.__name__}."):
        importlib.import_module(module_info.name)


_import_all_inventory_models()


def _still_clock() -> float:
    """A reading far along (2**30 seconds, exact): a deadline that is not counted
    from the start of the judgment or the read is already past."""
    return 2.0**30


@pytest.fixture(autouse=True)
def _schema_clocks_stand_still(monkeypatch):
    """Every judgment and every read of a published schema in this suite reads a
    processor-time clock that stands still (`device_config._cpu_clock` and
    `_read_cpu_clock`), so no test's outcome depends on how fast the host runs: a
    judgment ends at its step budget, its cap on errors, or its cap on one match,
    never at a ceiling. A test of a ceiling patches one of the two names with a clock
    of its own; the fixture runs first, so the test's own clock is the one read."""
    monkeypatch.setattr(device_config, "_cpu_clock", _still_clock)
    monkeypatch.setattr(device_config, "_read_cpu_clock", _still_clock)
