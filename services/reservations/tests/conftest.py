"""Fixtures shared by the reservations test files that use the private
in-memory-sqlite harness in tests/_harness.py (issue #628, mirrors auth's #511
split, PR #619).

setup_db is autouse and directory-scoped, so it runs for every test in this
directory, not only the ones that import from tests._harness. That is harmless by
construction: it creates and drops tables on the harness's own private engine, a
database instance no other test file in this directory touches (the files that
share app.database's engine instead, or build their own fixture-scoped engine, are
listed in _harness.py's module docstring). The importable pieces (the engine, the
sessionmaker, override_get_db, override_bearer) live in tests/_harness.py rather
than here, because importing a fixture out of conftest.py into a test module is a
pytest anti-pattern; fixtures stay here where pytest's own discovery finds them.
"""

from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.routers.reservations import bearer_scheme
from app.services import reservation_service
from httpx import ASGITransport, AsyncClient

from tests._harness import engine, override_bearer, override_get_db


@pytest.fixture(autouse=True)
def _no_dependency_override_outlives_its_test():
    """Clear the app's dependency overrides after every test in this directory.

    Many files build their clients through a module helper (`_client_as` and its
    kin) that sets `get_db`, `get_current_user_payload`, and `bearer_scheme`
    overrides and never clears them, so the overrides of the last such test stayed
    on the shared `app` for the rest of the run. In a shuffled run (issue #1568,
    seed 4242) tests/test_fork_and_wiring_routes.py then ran before
    tests/test_request_body_limit.py, whose requests carry no credentials and must
    be refused by authentication: they reached the routes as the leaked user and
    answered 422 and 404. Clearing here, once for the directory, ends the leak at
    the one place every test passes through.
    """
    yield
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
async def setup_db():
    """Create and drop the shared in-memory schema around every test."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture(autouse=True)
def _no_transit_gear_by_default():
    """Stub cabling's transit-gear lookup for every test in this directory.

    Issue #646 phase 3: build_utilization_report defaults include_transit=True
    and, when the window has an in_legacy reservation, calls cabling's
    /internal/forks/devices/batch. This sandbox has no reachable cabling
    service, so without this fixture every router-level utilization test that
    seeds an in-window reservation would 503 (transit_gear_unavailable)
    instead of exercising its own assertions, and every direct
    build_utilization_report call in test_reporting_service.py /
    test_fleet_report.py / test_reporting_edges.py would hit the network.
    Directory-scoped and autouse, matching setup_db above; the small number of
    tests that specifically cover transit-gear behavior patch
    app.services.reporting_service._fetch_transit_devices (or the lower-level
    _cabling_fork_devices_batch, for the chunking and failure-mode cases)
    inside their own body, which overrides this mock for their duration.
    """
    with patch(
        "app.services.reporting_service._fetch_transit_devices",
        new=AsyncMock(return_value={}),
    ):
        yield


@pytest.fixture
def make_client():
    """Return a factory for a dependency-override ASGI client wired to the test DB.

    `make_client()` builds an anonymous client (get_current_user_payload left
    un-overridden); `make_client(payload)` additionally overrides
    get_current_user_payload to return that JWT-claims dict (sub/username/role).
    Most migrated files keep their own small, differently-shaped client helper
    (a fixed user, a sub/role-parameterized helper, admin-vs-non-admin fixture
    pairs) rather than forcing every call site onto this one signature; this
    factory is here for files that want it directly.
    """

    def _make(payload: dict | None = None) -> AsyncClient:
        app.dependency_overrides[get_db] = override_get_db
        if payload is not None:
            app.dependency_overrides[get_current_user_payload] = lambda: payload
        app.dependency_overrides[bearer_scheme] = override_bearer
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    yield _make
    app.dependency_overrides.clear()


_TELL_DEVICE_SET = reservation_service._tell_device_set


@pytest.fixture(autouse=True)
def _cabling_takes_the_number_of_every_edit():
    """Stub the call an edit of an ACTIVE reservation's devices makes to cabling before it
    commits (RES-FORK-27), for every test in this directory.

    This sandbox has no cabling, so without it every test that edits the devices of an
    ACTIVE reservation, whatever it is about, would be answered 503. A test of that call,
    or one whose stand-in answers it, asks for `edits_tell_cabling` below.
    """
    with patch("app.services.reservation_service._tell_device_set", new=AsyncMock()):
        yield


@pytest.fixture
def edits_tell_cabling(_cabling_takes_the_number_of_every_edit):
    """The real call, which goes out through `_cabling_fork_call`."""
    with patch("app.services.reservation_service._tell_device_set", new=_TELL_DEVICE_SET):
        yield
