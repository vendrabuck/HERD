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
    connect_nats,
    decode_event_object,
    ensure_consumer,
    ensure_stream_exists,
    heartbeat_interval,
    log_consumer_connect_failure,
    log_consumer_setup_failure,
    log_consumer_stream_check_failure,
    nak_delay,
    parse_nak_backoff_schedule,
    process_batch_with_heartbeat,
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
# from the explicit `nak(delay=...)` call in process_message's transient
# branch (NATS_NAK_BACKOFF_SECONDS below), not from this config.
NATS_MAX_DELIVER = 5
# Read from settings (NATS_ACK_WAIT_SECONDS, issue #944; production 30, validated
# at least 2 at load). Never hardcode it here.
NATS_ACK_WAIT_SECONDS = settings.nats_ack_wait_seconds
# Work-in-progress heartbeat cadence (issue #911, the shared
# herd_common.jetstream.keep_messages_alive, which execution's loop shares too,
# issue #944).
# A webhook fan-out can run past ack_wait (up to WEBHOOK_DELIVERY_ATTEMPTS
# POSTs of WEBHOOK_DELIVERY_TIMEOUT_SECONDS each plus backoff), and a
# redelivery mid-flight would POST the same event to the receiver again.
# Half of ack_wait leaves margin for a late heartbeat; a crashed consumer stops
# heartbeating, so ack_wait still expires and the message correctly redelivers.
NATS_HEARTBEAT_SECONDS = heartbeat_interval(NATS_ACK_WAIT_SECONDS)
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


async def _publish_to_dlq(js, payload: bytes, subject: str = NATS_DLQ_SUBJECT) -> None:
    try:
        await js.publish(subject, payload)
    except Exception:
        logger.error("Failed to publish to integration webhooks DLQ", exc_info=True)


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

    A transient failure NAKs with an explicit `delay=` (issue #895: a bare
    `msg.nak()` redelivers immediately regardless of any ConsumerConfig
    `backoff`, which itself only ever timed ack-timeout redeliveries, never a
    NAK), so the redelivery actually waits
    NATS_NAK_BACKOFF_SECONDS[min(num_delivered - 1, ...)] seconds.
    """
    # A body that is not UTF-8 JSON, or is JSON but not an object, is poison
    # (issue #1074: a non-object body used to escape unsettled).
    event_data = decode_event_object(msg.data)
    if event_data is None:
        logger.error(
            "Poison message on stream; routing to DLQ",
            extra={"action": "nats_poison_message", "dlq_subject": dlq_subject},
        )
        await _publish_to_dlq(js, msg.data, subject=dlq_subject)
        await msg.ack()
        return "dlq"

    try:
        await handler(
            event_data,
            msg.data,
            session_factory,
            event_dedupe_key(event_data, msg),
        )
    except Exception as exc:
        num_delivered = getattr(getattr(msg, "metadata", None), "num_delivered", 1) or 1
        if num_delivered >= max_deliver:
            logger.error(
                "Message exhausted max_deliver; routing to DLQ",
                extra={
                    "action": "nats_dlq_exhausted",
                    "delivered": num_delivered,
                    "event": event_data.get("event"),
                    "dlq_subject": dlq_subject,
                },
                exc_info=exc,
            )
            await _publish_to_dlq(js, msg.data, subject=dlq_subject)
            await msg.ack()
            return "dlq"
        delay = nak_delay(num_delivered, NATS_NAK_BACKOFF_SECONDS)
        logger.warning(
            "Transient error processing NATS message; NAK for retry",
            extra={
                "action": "nats_message_nak",
                "delivered": num_delivered,
                "delay_seconds": delay,
                "event": event_data.get("event"),
            },
            exc_info=exc,
        )
        await msg.nak(delay=delay)
        return "nak"

    await msg.ack()
    return "ack"


async def process_batch(
    msgs: list,
    js,
    session_factory: Callable,
    *,
    dlq_subject: str = NATS_DLQ_SUBJECT,
    handler: Callable[[dict, bytes, Callable, str | None], Awaitable[None]] | None = None,
) -> None:
    """Process one fetched batch with the in-progress heartbeat running (issue
    #911): every message not yet settled, the running one and any queued
    behind it, gets `in_progress` every NATS_HEARTBEAT_SECONDS, so a slow
    handler never reaches ack_wait. Every durable's consumer loop goes through
    here, so no loop can skip the heartbeat."""

    # Resolved at call time so a test patching `handle_event` still takes effect.
    handler_fn = handler or handle_event

    async def _one(msg) -> None:
        await process_message(msg, js, handler_fn, session_factory, dlq_subject=dlq_subject)

    await process_batch_with_heartbeat(msgs, _one, NATS_HEARTBEAT_SECONDS)


async def start_nats_consumer(app) -> bool:
    """Start both webhook delivery consumers as background tasks during lifespan.

    Two subscriptions, set up identically apart from their stream/subject/
    durable/DLQ knobs (see the module docstring): HERD_RESERVATIONS /
    herd.reservations.* (the original consumer) and HERD_HEALTH /
    herd.health.* (issue #831). Both dispatch to the same `handle_event`.

    Never raises an `Exception`: a failed connect, or a failed setup after a
    good connect, is logged through herd_common.jetstream's consumer warnings
    (issue #1418, INTEG-CONSUME-3) and the service keeps serving its API;
    nothing retries either in this process. Returns True when both consumers
    are running and False after either failure, so the schema gate's line
    after a deferred start says which happened (issue #1592, OPS-SCHEMA-7).
    """
    import nats
    from nats.js.api import ConsumerConfig

    # The reservations subscription is set up first, then the health one; a
    # failed setup stops the start there, so a durable the start did not reach
    # is not running either (issue #1418 names each in its warning).
    subscriptions = (
        (NATS_STREAM, NATS_SUBJECT_PATTERN, NATS_DURABLE, NATS_DLQ_SUBJECT, "nats_consumer_task"),
        (
            HEALTH_STREAM,
            HEALTH_SUBJECT_PATTERN,
            HEALTH_DURABLE,
            HEALTH_DLQ_SUBJECT,
            "nats_health_consumer_task",
        ),
    )
    durables = [durable for _, _, durable, _, _ in subscriptions]

    try:
        # Bounded first connect, unlimited reconnects once connected (issue
        # #1083): a broker that is down at boot raises after a few tries, so the
        # warning below is reachable and the service runs without the consumers;
        # an established connection still retries forever.
        nc = await connect_nats(settings.nats_url)
    except Exception as exc:
        log_consumer_connect_failure(logger, exc, not_running=durables)
        return False
    app.state.nats = nc

    running: list[str] = []
    try:
        js = nc.jetstream()

        from app.database import AsyncSessionLocal

        async def _make_subscription(
            stream: str,
            subject_pattern: str,
            durable: str,
            dlq_subject: str,
        ):
            try:
                await ensure_stream_exists(js, name=stream, subjects=[subject_pattern])
            except Exception as exc:
                log_consumer_stream_check_failure(logger, exc, stream=stream)

            consumer_config = ConsumerConfig(
                max_deliver=NATS_MAX_DELIVER,
                ack_wait=NATS_ACK_WAIT_SECONDS,
            )
            # Create-or-update the durable to match consumer_config BEFORE
            # pull_subscribe binds to it (issue #895): pull_subscribe alone
            # only creates a durable that is missing, and otherwise binds to
            # whatever config the server already has, so a durable created
            # under the old `backoff`-carrying config would silently keep it
            # forever on a persistent NATS volume (`make prod`) without this
            # explicit update. See herd_common.jetstream.ensure_consumer.
            await ensure_consumer(
                js,
                stream=stream,
                subject=subject_pattern,
                durable=durable,
                config=consumer_config,
            )
            psub = await js.pull_subscribe(
                subject_pattern,
                durable=durable,
                config=consumer_config,
            )

            async def _consumer_loop():
                while True:
                    try:
                        # batch is deliberately 1: nats-py's multi-message fetch holds
                        # already-received messages until the batch fills or the
                        # deadline expires, which added up to NATS_FETCH_TIMEOUT_SECONDS
                        # of latency to every event (issue #648); the batch=1 path
                        # returns the first message immediately. Do not "optimize"
                        # this back to a batch without a pull API that returns
                        # partial batches promptly.
                        msgs = await psub.fetch(1, timeout=NATS_FETCH_TIMEOUT_SECONDS)
                    except asyncio.CancelledError:
                        raise
                    except (nats.errors.TimeoutError, asyncio.TimeoutError):
                        # No messages this cycle; the fetch also re-establishes
                        # delivery after a broker reconnect.
                        continue
                    except Exception:
                        logger.warning(
                            "NATS pull fetch failed for %s; will retry",
                            subject_pattern,
                            exc_info=True,
                        )
                        await asyncio.sleep(NATS_FETCH_TIMEOUT_SECONDS)
                        continue
                    await process_batch(
                        msgs,
                        js,
                        AsyncSessionLocal,
                        dlq_subject=dlq_subject,
                    )

            return asyncio.create_task(_consumer_loop())

        for stream, subject_pattern, durable, dlq_subject, task_attr in subscriptions:
            task = await _make_subscription(stream, subject_pattern, durable, dlq_subject)
            setattr(app.state, task_attr, task)
            running.append(durable)
    except Exception as exc:
        failed_stream, _, failed_durable, _, _ = subscriptions[len(running)]
        log_consumer_setup_failure(
            logger,
            exc,
            durable=failed_durable,
            stream=failed_stream,
            not_running=durables[len(running) :],
            running=running,
        )
        return False
    logger.info("Integration webhook NATS consumers started (reservations + health)")
    return True


async def stop_nats_consumer(app) -> None:
    for task_attr in ("nats_consumer_task", "nats_health_consumer_task"):
        task = getattr(app.state, task_attr, None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    nc = getattr(app.state, "nats", None)
    if nc:
        try:
            await nc.close()
        except Exception:
            logger.warning("Failed to close NATS connection", exc_info=True)
