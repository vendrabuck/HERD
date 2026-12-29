"""Unit tests for the strict reservation cancel (`tests/integration/_reservation_teardown.py`).

The stack is faked with `httpx.MockTransport`, so these run with no stack: they pin
the one request the helper sends, that only 204 passes, and that every other answer
fails the test with its status and body; and, for several reservations, that each one
is tried before one error names those that were refused.
"""

import httpx
import pytest

from tests.integration import _reservation_teardown as rt


def _client(status: int, body: str, seen: list[tuple[str, str]]) -> httpx.AsyncClient:
    def answer(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(status, text=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="https://stack/api")


@pytest.mark.asyncio
async def test_a_204_passes_after_one_delete_of_that_reservation():
    seen: list[tuple[str, str]] = []
    async with _client(204, "", seen) as client:
        await rt.cancel_reservation_checked(client, "r1")
    assert seen == [("DELETE", "/api/reservations/r1")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 401, 403, 404, 409, 422, 429, 500, 502, 503, 504])
async def test_any_other_answer_fails_with_its_status_and_body(status):
    async with _client(status, "why it was refused", []) as client:
        with pytest.raises(rt.ReservationTeardownError) as caught:
            await rt.cancel_reservation_checked(client, "r1")
    assert str(caught.value) == (
        f"reservation r1 could not be cancelled during teardown: {status} why it was refused"
    )


@pytest.mark.asyncio
async def test_every_reservation_is_tried_before_one_error_names_the_refused():
    tried: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        reservation_id = request.url.path.rsplit("/", 1)[1]
        tried.append(reservation_id)
        if reservation_id == "lost":
            raise httpx.ReadTimeout("no answer in time")
        return httpx.Response(204 if reservation_id == "ends" else 500, text="broken")

    transport = httpx.MockTransport(answer)
    async with httpx.AsyncClient(transport=transport, base_url="https://stack/api") as client:
        with pytest.raises(rt.ReservationTeardownError) as caught:
            await rt.cancel_reservations_checked(client, ["stays", "lost", "ends"])
        assert tried == ["stays", "lost", "ends"]
        await rt.cancel_reservations_checked(client, ["ends"])
        await rt.cancel_reservations_checked(client, [])
    assert str(caught.value) == (
        "stays: ReservationTeardownError: reservation stays could not be cancelled during "
        "teardown: 500 broken; lost: ReadTimeout: no answer in time"
    )
