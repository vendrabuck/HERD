"""Strict reservation cancel for integration tests.

A cancel that is refused, or that fails with a 5xx, leaves the reservation live. A
teardown that drops the answer then fails one step later, in the topology or device
delete, with a 409 that names the reservation and says nothing about why it is
still there. So a test cancels through `cancel_reservation_checked`, which raises
`ReservationTeardownError` with the status and the body of the cancel itself.

Only 204 passes. A second cancel of a reservation that already ended answers 204
too, so a teardown may repeat a cancel its body made. A 404 is raised, unlike in the
delete helpers: reservations are never deleted, so it means a wrong id or a caller
who may not cancel this one, and the reservation is still live.

The 204 is trusted and the reservation is not read back.
"""


class ReservationTeardownError(AssertionError):
    """A reservation could not be cancelled during test teardown."""


async def cancel_reservation_checked(client, reservation_id: str) -> None:
    """Cancel the reservation; raise ReservationTeardownError on any answer but 204."""
    resp = await client.delete(f"/reservations/{reservation_id}")
    if resp.status_code == 204:
        return
    raise ReservationTeardownError(
        f"reservation {reservation_id} could not be cancelled during teardown: "
        f"{resp.status_code} {resp.text}"
    )


async def cancel_reservations_checked(client, reservation_ids) -> None:
    """`cancel_reservation_checked` over several reservations: each one is tried before
    a single ReservationTeardownError names every one that could not be cancelled."""
    failures: list[str] = []
    for reservation_id in reservation_ids:
        try:
            await cancel_reservation_checked(client, reservation_id)
        except Exception as exc:
            failures.append(f"{reservation_id}: {type(exc).__name__}: {exc}")
    if failures:
        raise ReservationTeardownError("; ".join(failures))
