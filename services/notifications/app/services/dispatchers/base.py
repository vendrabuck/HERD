import uuid
from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class DispatchMessage:
    user_id: uuid.UUID
    event_type: str
    title: str
    body: str
    data: dict = field(default_factory=dict)
    # Source NATS stream+sequence for idempotency (e.g. "HERD_RESERVATIONS:42").
    # None when not dispatched from a NATS event; such rows are not deduplicated.
    dedupe_key: str | None = None
    # The body with the reservation's purpose in it, for a channel only the recipient
    # reads (issue #2153). None when there is nothing to add to `body`.
    owner_body: str | None = None

    @property
    def private_body(self) -> str:
        """The text for a channel only the recipient reads: the bell and their email.

        Every other channel (chat, a webhook) has readers who may not see the
        reservation, so it sends `body`, which never holds the purpose.
        """
        return self.owner_body or self.body


class Dispatcher(Protocol):
    channel: str

    async def send(self, session_factory, message: DispatchMessage) -> None: ...
