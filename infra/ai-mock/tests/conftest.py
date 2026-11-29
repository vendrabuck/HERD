"""Fixtures for the AI mock's tests: the real HTTP server on an ephemeral loopback port."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

# The mock is one module beside this directory, not an installed package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ai_mock  # noqa: E402


@pytest.fixture
def server():
    mock = ai_mock.MockServer(("127.0.0.1", 0))
    thread = threading.Thread(target=mock.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    yield mock
    mock.shutdown()
    mock.server_close()
