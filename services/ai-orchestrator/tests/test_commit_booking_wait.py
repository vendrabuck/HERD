"""How long a commit waits for its booking (issue #2358, AI-COMMIT-12): as long as
reservations may take to answer, so a booking that works is never told as one of unknown
outcome. tests/unit/test_booking_wait_parity.py compares the values with reservations.

The functional tests run `POST /commit` against a real local server in reservations' place,
so httpx's own read timeout is what ends the wait. Their bounds are fractions of a second.
"""

import asyncio
import json
import time

import httpx
import pytest
from app import config as config_module
from app.services import committer

from tests._commit_route import RESERVATION_ID, TOPOLOGY_ID, commit

SLACK_S = 2.0


def test_the_wait_is_the_sum_of_what_reservations_may_take_and_a_margin():
    """10 + 10 + 20 before its commit; 10 + 31.5 + 31.5 + 10 + 20 after it, for a window that
    starts now; 30 for the locks on the devices."""
    assert committer.booking_bound_seconds() == 143.0
    timeout = committer.booking_timeout()
    assert timeout.read == 173.0
    assert (timeout.connect, timeout.write, timeout.pool) == (15.0,) * 3


async def test_only_the_booking_waits_longer_than_the_commits_other_requests():
    sent: dict[str, httpx.Request] = {}
    await commit({"book": (500, None)}, sent=sent)
    refused = {step: request.extensions["timeout"] for step, request in sent.items()}
    assert refused.pop("book") == {"connect": 15.0, "read": 173.0, "write": 15.0, "pool": 15.0}
    assert set(refused) == {"devices", "ports", "create", "save", "validate", "rollback"}
    assert all(set(timeout.values()) == {15.0} for timeout in refused.values()), refused


class _LateReservations:
    """A real server on 127.0.0.1 that books after `delay_s` and then answers its create."""

    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        head = await reader.readuntil(b"\r\n\r\n")
        [length] = [
            int(line.split(b":", 1)[1])
            for line in head.split(b"\r\n")
            if line.lower().startswith(b"content-length:")
        ]
        await reader.readexactly(length)
        try:
            await asyncio.sleep(self.delay_s)
            body = json.dumps({"id": RESERVATION_ID}).encode()
            writer.write(
                b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    async def __aenter__(self) -> str:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def __aexit__(self, *exc) -> None:
        self._server.close()


def _scale_down(monkeypatch, *, others: float, margin: float) -> None:
    monkeypatch.setattr(committer, "HTTP_TIMEOUT", others)
    monkeypatch.setattr(committer, "BOOKING_REQUEST_SECONDS", 0.0)
    monkeypatch.setattr(committer, "BOOKING_TOPOLOGY_CHECK_SECONDS", 0.0)
    monkeypatch.setattr(committer, "BOOKING_RETRY_WAITS_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(committer, "BOOKING_MARGIN_SECONDS", margin)


async def test_a_booking_answered_after_the_commits_other_timeouts_is_a_success(monkeypatch):
    """The issue's case, scaled down: the answer comes after 0.6 seconds, past the 0.3 of
    the commit's other requests and inside the booking's own bound."""
    _scale_down(monkeypatch, others=0.3, margin=20.0)
    async with _LateReservations(delay_s=0.6) as url:
        monkeypatch.setattr(config_module.settings, "reservations_service_url", url)
        resp, called = await commit(real_server=url)
    assert resp.status_code == 200, resp.text
    assert resp.json()["reservation_id"] == RESERVATION_ID
    assert resp.json()["topology_id"] == TOPOLOGY_ID
    assert called[-1] == "push"


async def test_a_booking_past_its_bound_is_one_that_may_have_been_made(monkeypatch):
    _scale_down(monkeypatch, others=5.0, margin=0.3)
    async with _LateReservations(delay_s=10.0) as url:
        monkeypatch.setattr(config_module.settings, "reservations_service_url", url)
        started = time.monotonic()
        resp, called = await commit(real_server=url)
        elapsed = time.monotonic() - started
    assert resp.status_code == 502, resp.text
    assert resp.json()["detail"].startswith("The reservation may have been booked: no clear")
    assert "rollback" not in called
    assert elapsed < 0.3 + SLACK_S


@pytest.mark.parametrize("attempts", [1, 2, 4])
def test_the_bound_counts_one_attempt_more_than_there_are_waits(monkeypatch, attempts):
    monkeypatch.setattr(committer, "BOOKING_RETRY_WAITS_SECONDS", (1.0,) * (attempts - 1))
    each = attempts * 10.0 + (attempts - 1) * 1.0
    assert committer.booking_bound_seconds() == 50.0 + 2 * each + 30.0
