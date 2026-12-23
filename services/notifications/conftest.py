import os
from unittest.mock import AsyncMock

import httpx
import pytest

os.environ["DB_SCHEMA"] = ""
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["SECRET_KEY"] = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"
os.environ["INTERNAL_API_TOKEN"] = "test-internal-token"
os.environ["USER_PROFILE_SERVICE_URL"] = "http://test-user-profile:8000"
os.environ["NATS_URL"] = "nats://test-nats:4222"


@pytest.fixture(autouse=True)
def reservation_names_read(monkeypatch):
    """The read of a reservation's name (issue #2153), unreachable unless a test answers
    it: no test sends it for real. Returns the stand-in for `call_service`. Each test
    starts with no pause left by another's unanswered read."""
    from app.services import event_router
    from herd_common import reservation_names

    monkeypatch.setattr(event_router, "_names_read_pause", reservation_names.NamesReadPause())

    read = AsyncMock(side_effect=httpx.ConnectError("reservations is down"))
    monkeypatch.setattr(reservation_names, "call_service", read)
    return read
