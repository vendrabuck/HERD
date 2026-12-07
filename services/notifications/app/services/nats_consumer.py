"""NATS consumer: subscribe to reservation lifecycle events and dispatch notifications."""

import logging
from collections.abc import Awaitable, Callable

from herd_common.db_refusal import is_data_exception, sqlstate_of
from herd_common.jetstream import (
    DurableSubscription,
    PermanentMessageError,
    parse_nak_backoff_schedule,
    process_durable_message,
    run_durable_consumer,
    stop_durable_consumer,
)
from herd_common.outbox import event_dedupe_key

from app.config import settings
from app.services import event_router
from app.services.dispatchers import default_dispatchers
from app.services.dispatchers.base import Dispatcher, DispatchMessage
from app.services.preferences_client import get_preferences_client

logger = logging.getLogger(__name__)

NATS_STREAM = "HERD_RESERVATIONS"
NATS_SUBJECT_PATTERN = "herd.reservations.*"
NATS_DURABLE = "notifications-consumer"
# JetStream consumer policy (issue #895: no `backoff` on ConsumerConfig; a
# `backoff` list used to make JetStream silently replace the server-side
# ack_wait with backoff[0], measured 1s against nats-server 2.10.29 instead of
# the intended 30s). Redelivery timing for a transient error comes entirely
# from the explicit `nak(delay=...)` call in the transient branch of
# herd_common.jetstream.process_durable_message, reached through
# process_message (NATS_NAK_BACKOFF_SECONDS below), not from this config.
NATS_MAX_DELIVER = 5
# Read from settings (NATS_ACK_WAIT_SECONDS, issue #944; production 30, validated
# at least 2 at load). Never hardcode it here.
NATS_ACK_WAIT_SECONDS = settings.nats_ack_wait_seconds
# Work-in-progress heartbeat (issue #911): the shared runtime resets the ack
# timer of every in-flight message at heartbeat_interval(NATS_ACK_WAIT_SECONDS),
# half of the ack_wait it gives the durables (issue #944, derived only in
# herd_common.jetstream), so a slow dispatcher (email, outbound channels)
# cannot trigger an ack-timeout redelivery of a message still in flight; a
# crashed consumer stops heartbeating, so ack_wait still expires and the
# message correctly redelivers.
# NAK-delay schedule (issue #895), from Settings so it is a knob
# (NATS_NAK_BACKOFF_SECONDS): production defaults to [1, 5, 15, 60, 120];
# docker-compose.override.yml pins a short dev/test schedule. Parsed once at
# import time; nak_delay() maps a message's num_delivered to the entry to
# pass as msg.nak(delay=...).
NATS_NAK_BACKOFF_SECONDS = parse_nak_backoff_schedule(settings.nats_nak_backoff_seconds)
NATS_DLQ_SUBJECT = "herd.reservations.dlq.notifications"
# Pull-consumer fetch tuning. A pull consumer re-establishes on the next fetch
# after a broker reconnect, which a push subscription does not do reliably, so it
# survives a NATS restart (issue #21).
NATS_FETCH_TIMEOUT_SECONDS = 5

# ROADMAP #13 iter 2: second subscription for device health transitions.
# Same handler dispatch (event_router branches by `event` field) but a
# distinct durable consumer + DLQ so a stuck health-event consumer cannot
# stall the reservation event stream and vice versa.
HEALTH_STREAM = "HERD_HEALTH"
HEALTH_SUBJECT_PATTERN = "herd.health.*"
HEALTH_DURABLE = "notifications-health-consumer"
HEALTH_DLQ_SUBJECT = "herd.health.dlq.notifications"

# Set up in this order: a failed setup of the reservations durable leaves the
# health one to the retry as well (issue #1418 names each in its warning).
SUBSCRIPTIONS = (
    DurableSubscription(
        stream=NATS_STREAM,
        subject=NATS_SUBJECT_PATTERN,
        durable=NATS_DURABLE,
        dlq_subject=NATS_DLQ_SUBJECT,
        task_attr="nats_consumer_task",
    ),
    DurableSubscription(
        stream=HEALTH_STREAM,
        subject=HEALTH_SUBJECT_PATTERN,
        durable=HEALTH_DURABLE,
        dlq_subject=HEALTH_DLQ_SUBJECT,
        task_attr="nats_health_consumer_task",
    ),
)


# The fixed text of the PermanentMessageError a message whose delivery the database
# refused for a value of the row is dead-lettered with (issue #1822). It names no
# value: the SQLSTATEs are on the `notification_refused_by_database` lines.
REFUSED_BY_DATABASE_TEXT = "the database refused a value built from this message"


async def _dispatch(
    dispatchers: list[Dispatcher],
    session_factory,
    message: DispatchMessage,
) -> bool:
    """Deliver `message` on each channel its recipient has on. Returns whether a
    channel's write was refused by the database for a value of the row (SQLSTATE
    class 22, `herd_common.db_refusal.is_data_exception`): that channel is logged
    `notification_refused_by_database` with the SQLSTATE and skipped, and the other
    channels still run (issue #1822). Any other error propagates."""
    prefs = await get_preferences_client().get(message.user_id)
    if not prefs.event_enabled(message.event_type):
        logger.debug(
            "Event opted out by user prefs",
            extra={
                "action": "notification_opted_out",
                "event": message.event_type,
                "user_id": str(message.user_id),
            },
        )
        return False
    refused = False
    for dispatcher in dispatchers:
        if not prefs.channel_enabled(dispatcher.channel):
            continue
        try:
            await dispatcher.send(session_factory, message)
        except Exception as exc:
            if not is_data_exception(exc):
                raise
            refused = True
            logger.error(
                "Notification refused by the database; other channels and recipients "
                "still delivered",
                extra={
                    "action": "notification_refused_by_database",
                    "channel": dispatcher.channel,
                    "user_id": str(message.user_id),
                    "event": message.event_type,
                    "sqlstate": sqlstate_of(exc),
                },
            )
    return refused


async def handle_event(
    event: dict,
    session_factory,
    dedupe_key: str | None = None,
    dispatchers: list[Dispatcher] | None = None,
) -> None:
    """Deliver the event's messages, one recipient at a time, in order.

    A channel write the database refuses for a value of the row (`_dispatch`) costs
    only that channel of that recipient: the rest are still delivered, and then
    PermanentMessageError is raised with REFUSED_BY_DATABASE_TEXT, so the message is
    dead-lettered on this delivery rather than retried (issue #1822). Any other error
    propagates at once, as before, and the message is retried; the recipients
    already delivered collapse on the redelivery by the dedupe key.
    """
    dispatchers = dispatchers if dispatchers is not None else default_dispatchers()
    messages = await event_router.build_messages(event)
    refused = False
    for message in messages:
        # Stamp the source-message dedupe key on every recipient row so a
        # redelivery collapses per (user, message). Uniqueness is the composite
        # (user_id, dedupe_key), so distinct recipients each still get a row.
        message.dedupe_key = dedupe_key
        if await _dispatch(dispatchers, session_factory, message):
            refused = True
    if refused:
        raise PermanentMessageError(REFUSED_BY_DATABASE_TEXT)


async def process_message(
    msg,
    js,
    handler: Callable[[dict, Callable, str | None], Awaitable[None]],
    session_factory: Callable,
    *,
    max_deliver: int = NATS_MAX_DELIVER,
    dlq_subject: str = NATS_DLQ_SUBJECT,
) -> str:
    """Process one NATS message. Returns 'ack', 'nak', or 'dlq'.

    The settling is the shared runtime's (`herd_common.jetstream.process_durable_message`):
    a body that is not a JSON object is dead-lettered and acked (issue #1074), a
    handler that returns acks, a handler that raises PermanentMessageError
    (`handle_event`, issue #1822) is dead-lettered and acked on that delivery, and
    a handler that raises anything else NAKs with an explicit `delay=` from
    NATS_NAK_BACKOFF_SECONDS (issue #895) until `max_deliver`, where the message is
    dead-lettered and acked.
    """

    async def _handle(event_data: dict, delivered) -> None:
        # Idempotency key: the producer-stamped payload `event_id` (outbox,
        # issue #21), which survives a relay republish under a new stream
        # sequence; falls back to "<stream>:<sequence>" for pre-outbox events.
        await handler(event_data, session_factory, event_dedupe_key(event_data, delivered))

    return await process_durable_message(
        msg,
        js,
        _handle,
        max_deliver=max_deliver,
        nak_schedule=NATS_NAK_BACKOFF_SECONDS,
        dlq_subject=dlq_subject,
        log=logger,
    )


async def start_nats_consumer(app) -> bool:
    """Start the NATS consumers on the shared durable-consumer runtime
    (`herd_common.jetstream.run_durable_consumer`, issue #1350).

    Two subscriptions (SUBSCRIPTIONS):
    - HERD_RESERVATIONS / herd.reservations.* (since iter 1 of notifications)
    - HERD_HEALTH / herd.health.* (ROADMAP #13 iter 2)

    Both route through the same `handle_event` since `event_router` branches
    by the `event` field. Distinct durable consumer names + DLQs so a stuck
    health-event subscriber cannot block reservation events and vice versa.

    A failed connect, or a failed setup after a good connect, does not raise
    out of here: it is logged (INTEG-NCONSUME-3) and retried in the background
    with a capped backoff, and the service keeps serving its API meanwhile.
    Returns True when both consumers are running and False when the start left
    any of them to the retry, so the schema gate's line after a deferred start
    says which happened (issue #1592, OPS-SCHEMA-7).
    """
    from app.database import AsyncSessionLocal

    def _get_db_session():
        class _SessionCtx:
            async def __aenter__(self):
                self._session = AsyncSessionLocal()
                return self._session

            async def __aexit__(self, *args):
                await self._session.close()

        return _SessionCtx()

    async def _process(msg, js, subscription: DurableSubscription) -> None:
        # Resolved at call time so a test patching `process_message` or
        # `handle_event` still takes effect.
        await process_message(
            msg, js, handle_event, _get_db_session, dlq_subject=subscription.dlq_subject
        )

    return await run_durable_consumer(
        app,
        url=settings.nats_url,
        subscriptions=SUBSCRIPTIONS,
        max_deliver=NATS_MAX_DELIVER,
        ack_wait=NATS_ACK_WAIT_SECONDS,
        fetch_timeout=NATS_FETCH_TIMEOUT_SECONDS,
        process_message=_process,
        log=logger,
        started_line="NATS consumers started (reservations + health)",
    )


async def stop_nats_consumer(app) -> None:
    """Stop the start retry, both consumer loops, and the connection
    (`herd_common.jetstream.stop_durable_consumer`)."""
    await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=logger)
