"""NATS consumer: fan reservation lifecycle and device health events out to
registered webhooks.

Two durable pull consumers, mirroring the notifications service's shape
(services/notifications/app/services/nats_consumer.py):

- HERD_RESERVATIONS / herd.reservations.* (reservation lifecycle events)
- HERD_HEALTH / herd.health.* (issue #831: device.health_transition)

Both route through the same `handle_event`, since every payload on both
streams carries the same `event` discriminator key (reservation payloads use
it, e.g. "reservation.created"; execution's health scheduler stamps
"device.health_transition" under the identical key, see
services/execution/app/services/health_scheduler.py); `handle_event` needs no
per-stream branching to read it. Distinct durable consumer names and DLQ
subjects, so a stuck health-event subscriber cannot block reservation
delivery and vice versa. `load_matching_targets` fans a message out to every
active WebhookSubscription whose `event_types` lists that event name
(app.services.delivery). The delivery ledger is the durable record: a slow or
failing receiver lands a `dead` ledger row, it never NAKs the NATS message, so
one bad target cannot re-fan-out to the others or stall the stream. The
message is NAK'd / dead-lettered only on an undecodable payload, an
unexpected consumer-loop error, or (issue #1106) a subscription's signing key
that could not be read from the secrets service (SigningKeyRetry).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from herd_common.jetstream import (
    DurableSubscription,
    parse_nak_backoff_schedule,
    process_durable_message,
    run_durable_consumer,
    stop_durable_consumer,
)
from herd_common.outbox import event_dedupe_key

from app.config import settings
from app.services.delivery import KEY_UNAVAILABLE, deliver_one, load_matching_targets

logger = logging.getLogger(__name__)

NATS_STREAM = "HERD_RESERVATIONS"
NATS_SUBJECT_PATTERN = "herd.reservations.*"
NATS_DURABLE = "integration-webhooks-consumer"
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
# Work-in-progress heartbeat (issue #911): the shared runtime heartbeats every
# in-flight message at heartbeat_interval(NATS_ACK_WAIT_SECONDS), half of the
# ack_wait it gives the durables (issue #944, derived only in
# herd_common.jetstream). A webhook fan-out can run past ack_wait (up to
# WEBHOOK_DELIVERY_ATTEMPTS POSTs of WEBHOOK_DELIVERY_TIMEOUT_SECONDS each plus
# backoff), and a redelivery mid-flight would POST the same event to the
# receiver again; a crashed consumer stops heartbeating, so ack_wait still
# expires and the message correctly redelivers.
# NAK-delay schedule (issue #895), from Settings so it is a knob
# (NATS_NAK_BACKOFF_SECONDS): production defaults to [1, 5, 15, 60, 120];
# docker-compose.override.yml pins a short dev/test schedule. Parsed once at
# import time; nak_delay() maps a message's num_delivered to the entry to
# pass as msg.nak(delay=...).
NATS_NAK_BACKOFF_SECONDS = parse_nak_backoff_schedule(settings.nats_nak_backoff_seconds)
# 4-token DLQ subject, deliberately outside the 3-token consumer filter so a
# dead-lettered message is not re-consumed in a poison loop.
NATS_DLQ_SUBJECT = "herd.reservations.dlq.integration"
NATS_FETCH_TIMEOUT_SECONDS = 5

# Issue #831: second durable consumer for device.health_transition events on
# HERD_HEALTH. Own stream, subject filter, durable name, and DLQ subject; same
# max_deliver/ack_wait/fetch-timeout knobs (no backoff, issue #895) and the
# same batch == 1 rule (issue #648) as the reservations consumer.
HEALTH_STREAM = "HERD_HEALTH"
HEALTH_SUBJECT_PATTERN = "herd.health.*"
HEALTH_DURABLE = "integration-webhooks-health-consumer"
HEALTH_DLQ_SUBJECT = "herd.health.dlq.integration"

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


class SigningKeyRetry(Exception):
    """Raised by handle_event when at least one subscription's signing key could
    not be read (issue #1106), so process_message NAKs the message and JetStream
    redelivers it. Its message is fixed text."""

    def __init__(self) -> None:
        super().__init__("a webhook signing key could not be read; the event is retried")


async def handle_event(
    event_data: dict,
    raw_body: bytes,
    session_factory: Callable,
    dedupe_key: str | None,
) -> None:
    """Fan one reservation or health event out to every matching active
    subscription.

    `dedupe_key` is the stable payload event_id used as the per-subscription
    delivery idempotency key. Delivery failures are recorded in the ledger, not
    raised, so the NATS message is acked regardless of individual outcomes, with
    one exception (issue #1106): when a subscription's signing key could not be
    read (deliver_one returned KEY_UNAVAILABLE), SigningKeyRetry is raised after
    every delivery has finished, so the message is NAK'd and redelivered; the
    redelivery skips every subscription already delivered.
    """
    event_name = event_data.get("event")
    if not event_name:
        logger.debug("Event missing `event` field; nothing to deliver")
        return
    targets = await load_matching_targets(session_factory, event_name)
    if not targets:
        return
    results = await asyncio.gather(
        *[
            deliver_one(
                session_factory,
                target,
                raw_body,
                str(dedupe_key),
                event_name,
                timeout=settings.webhook_delivery_timeout_seconds,
                attempts=settings.webhook_delivery_attempts,
            )
            for target in targets
        ],
        return_exceptions=True,
    )
    retry = False
    for target, result in zip(targets, results):
        if result == KEY_UNAVAILABLE:
            retry = True
        elif isinstance(result, Exception):
            # An unexpected error (e.g. the DB was unreachable) while recording a
            # delivery. We still ack the message; re-fanning out to every target
            # because one ledger write failed would double-send to the rest.
            logger.error(
                "Unexpected error delivering to webhook %s",
                target.id,
                exc_info=result,
            )
    if retry:
        raise SigningKeyRetry()


async def process_message(
    msg,
    js,
    handler: Callable[[dict, bytes, Callable, str | None], Awaitable[None]],
    session_factory: Callable,
    *,
    max_deliver: int = NATS_MAX_DELIVER,
    dlq_subject: str = NATS_DLQ_SUBJECT,
) -> str:
    """Process one NATS message. Returns 'ack', 'nak', or 'dlq'.

    The settling is the shared runtime's (`herd_common.jetstream.process_durable_message`):
    a body that is not a JSON object is dead-lettered and acked (issue #1074), a
    handler that returns acks, and a handler that raises NAKs with an explicit
    `delay=` from NATS_NAK_BACKOFF_SECONDS (issue #895) until `max_deliver`,
    where the message is dead-lettered and acked. This binds the service's
    handler shape: the raw body, the session factory, and the payload's
    `event_id` dedupe key (`event_dedupe_key`).
    """

    async def _handle(event_data: dict, delivered) -> None:
        await handler(
            event_data,
            delivered.data,
            session_factory,
            event_dedupe_key(event_data, delivered),
        )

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
    """Start both webhook delivery consumers on the shared durable-consumer
    runtime (`herd_common.jetstream.run_durable_consumer`, issue #1350).

    SUBSCRIPTIONS names the two durables (see the module docstring); both
    dispatch to the same `handle_event`, each with its own dead-letter subject.

    A failed connect, or a failed setup after a good connect, does not raise
    out of here: it is logged (INTEG-CONSUME-3) and retried in the background with
    a capped backoff, and the service keeps serving its API meanwhile. Returns
    True when both consumers are running and False when the start left any of
    them to the retry, so the schema gate's line after a deferred start says
    which happened (issue #1592, OPS-SCHEMA-7).
    """
    from app.database import AsyncSessionLocal

    async def _process(msg, js, subscription: DurableSubscription) -> None:
        # Resolved at call time so a test patching `process_message` or
        # `handle_event` still takes effect.
        await process_message(
            msg, js, handle_event, AsyncSessionLocal, dlq_subject=subscription.dlq_subject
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
        started_line="Integration webhook NATS consumers started (reservations + health)",
    )


async def stop_nats_consumer(app) -> None:
    """Stop the start retry, both consumer loops, and the connection
    (`herd_common.jetstream.stop_durable_consumer`)."""
    await stop_durable_consumer(app, subscriptions=SUBSCRIPTIONS, log=logger)
