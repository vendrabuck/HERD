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
import jsonschema
import pytest
from herd_common import device_config
from herd_common.collector_off import collector_off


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


@pytest.fixture(autouse=True)
def _judgments_run_with_the_collector_off(monkeypatch):
    """Every judgment in this suite runs with the cyclic garbage collector off. The
    schema library's walk runs inside `jsonschema.exceptions.best_match`, the call
    both of `herd_common.device_config`'s judgments make (the published schema's and
    the registry's), so the fixture wraps that name with `collector_off()`, the one
    helper for this (`herd_common.collector_off`, issue #2036): the collector is turned
    off when the walk starts and, unless another block is open, put back as it was when
    the walk ends, however it ends. Some tests here judge to the interpreter's recursion
    limit (CFG-SCHEMA-5); no automatic collection runs there, so no finalizer of garbage
    an earlier test left is called where it gets no frame. A finalizer the walk itself
    sets off still runs, and its exception still reaches `sys.unraisablehook`; garbage
    waits for the next collection after the walk. Every test gets it, so a judgment of
    any shape needs nothing of its own."""
    library_best_match = jsonschema.exceptions.best_match

    def best_match(*args, **kwargs):
        with collector_off():
            return library_best_match(*args, **kwargs)

    monkeypatch.setattr(jsonschema.exceptions, "best_match", best_match)


# Execution's live ledger rows (issues #2004 and #2005). A dynamic template's driver or
# hypervisor change, a dynamic template delete, and a hypervisor delete ask execution
# how many live ledger rows name what they change (`app.services.live_ledger.live_rows`),
# and EXECUTION_SERVICE_URL above refuses every connection, so each such write would
# answer 503. Every test therefore runs with execution answering 0 live rows, unless it
# requests `real_live_ledger_ask`, which leaves the real ask in place for the test to
# stub at the HTTP layer (tests/test_live_ledger_rows.py does).
@pytest.fixture(autouse=True)
def _execution_counts_no_live_ledger_rows(request, monkeypatch):
    if "real_live_ledger_ask" in request.fixturenames:
        return

    async def _no_live_rows(*, template_id=None, hypervisor_id=None) -> int:
        return 0

    monkeypatch.setattr("app.services.live_ledger.live_rows", _no_live_rows)


@pytest.fixture
def real_live_ledger_ask():
    """Keep the real ask of execution's live ledger rows for this test (see above)."""
