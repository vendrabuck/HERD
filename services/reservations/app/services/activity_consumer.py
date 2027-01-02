"""The activity consumer: the `device.activity` events of execution and inventory into
the ledger (issues #1944 and #1945, RES-ACTIVITY-6), and execution's `provision.progress`
events onto the reservations that wait for instances (issue #2584, RES-PROGRESS-1).

Reservations' durable pull consumers, on the shared runtime
(`herd_common.jetstream.run_durable_consumer`), started through the schema gate
(`start_consumer_when_schema_ready`) and stopped with `stop_durable_consumer`. Two
durables, one per producing stream, with the same handler:

- `reservations-execution-activity` on stream `HERD_EXECUTION`, filter
  `herd.execution.*`, dead-letter subject `herd.execution.dlq.reservations` (counted
  runs, issue #1944, and signs of work on instances, issue #2584);
- `reservations-inventory-activity` on stream `HERD_INVENTORY`, filter
  `herd.inventory.*`, dead-letter subject `herd.inventory.dlq.reservations` (committed
  config versions, issue #1945; an event that names no reservation, attributed by
  device and time, RES-ACTIVITY-3).

Each dead-letter subject has four tokens, outside its durable's filter, and is kept by
`HERD_DLQ` (`herd.*.dlq.>`).

Settlement (`process_message`, through `process_durable_message`):

- a body that is not a JSON object is dead-lettered and acked;
- an `event` other than `device.activity` and `provision.progress` is acked and writes
  nothing;
- a payload of either that its contract refuses
  (`herd_common.activity.parse_activity_event`,
  `herd_common.provision_progress.parse_provision_progress`) raises
  `PermanentMessageError` with the contract's fixed text, so it is dead-lettered on that
  delivery;
- any other failure (a database error) NAKs with the `NATS_NAK_BACKOFF_SECONDS` delay
  until `NATS_MAX_DELIVER`, where it is dead-lettered.

The runtime keeps its connection on `<app>.state.nats` and closes it at stop, but
reservations' `app.state.nats` is the outbox relay's own connection (`app/main.py`).
So the runtime is handed a host object of its own, kept on
`app.state.activity_consumer_host`, whose `state` holds the consumer's connection and
tasks: the two connections never replace or close each other.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

from herd_common.activity import (
    ACTIVITY_EVENT,
    ActivityEventRefused,
    parse_activity_event,
)
from herd_common.jetstream import (
    DurableSubscription,
    PermanentMessageError,
    parse_nak_backoff_schedule,
    process_durable_message,
    run_durable_consumer,
    stop_durable_consumer,
)
from herd_common.provision_progress import PROVISION_PROGRESS_EVENT, ProvisionProgressRefused

from app.config import settings
from app.services.activity_service import record_activity
from app.services.provision_progress import handle_progress_event

logger = logging.getLogger(__name__)

NATS_STREAM = "HERD_EXECUTION"
NATS_SUBJECT_PATTERN = "herd.execution.*"
NATS_DURABLE = "reservations-execution-activity"
NATS_DLQ_SUBJECT = "herd.execution.dlq.reservations"
INVENTORY_NATS_STREAM = "HERD_INVENTORY"
INVENTORY_NATS_SUBJECT_PATTERN = "herd.inventory.*"
INVENTORY_NATS_DURABLE = "reservations-inventory-activity"
INVENTORY_NATS_DLQ_SUBJECT = "herd.inventory.dlq.reservations"
# No `backoff` on the ConsumerConfig (issue #895): a transient error's redelivery
# timing comes from the explicit nak(delay=...) of process_durable_message.
NATS_MAX_DELIVER = 5
# From settings (NATS_ACK_WAIT_SECONDS, issue #944); never hardcoded here.
NATS_ACK_WAIT_SECONDS = settings.nats_ack_wait_seconds
NATS_NAK_BACKOFF_SECONDS = parse_nak_backoff_schedule(settings.nats_nak_backoff_seconds)
NATS_FETCH_TIMEOUT_SECONDS = 5
HOST_ATTR = "activity_consumer_host"

SUBSCRIPTIONS = (
    DurableSubscription(
        stream=NATS_STREAM,
        subject=NATS_SUBJECT_PATTERN,
        durable=NATS_DURABLE,
        dlq_subject=NATS_DLQ_SUBJECT,
        task_attr="activity_consumer_task",
    ),
    DurableSubscription(
        stream=INVENTORY_NATS_STREAM,
        subject=INVENTORY_NATS_SUBJECT_PATTERN,
        durable=INVENTORY_NATS_DURABLE,
        dlq_subject=INVENTORY_NATS_DLQ_SUBJECT,
        task_attr="inventory_activity_consumer_task",
    ),
)


async def handle_event(event_data: dict, session_factory) -> list:
    """Record one delivered event; returns the reservations it was written for.

    A `provision.progress` event goes to `provision_progress.handle_progress_event` and
    writes no activity. Any other `event` but `device.activity` returns at once with nothing
    written. A payload the contract refuses raises `PermanentMessageError` with the
    contract's fixed text. The write commits once, after every upsert; anything it raises
    propagates (a retry)."""
    if event_data.get("event") == PROVISION_PROGRESS_EVENT:
        try:
            await handle_progress_event(event_data, session_factory)
        except ProvisionProgressRefused as exc:
            raise PermanentMessageError(str(exc)) from None
        return []
    if event_data.get("event") != ACTIVITY_EVENT:
        return []
    try:
        event = parse_activity_event(event_data)
    except ActivityEventRefused as exc:
        raise PermanentMessageError(str(exc)) from None
    async with session_factory() as session:
        written = await record_activity(session, event)
        await session.commit()
    return written


async def process_message(
    msg,
    js,
    session_factory,
    *,
    max_deliver: int = NATS_MAX_DELIVER,
    dlq_subject: str = NATS_DLQ_SUBJECT,
) -> str:
    """Settle one message; returns 'ack', 'nak', or 'dlq' (module docstring)."""

    async def _handle(event_data: dict, delivered) -> None:
        await handle_event(event_data, session_factory)

    return await process_durable_message(
        msg,
        js,
        _handle,
        max_deliver=max_deliver,
        nak_schedule=NATS_NAK_BACKOFF_SECONDS,
        dlq_subject=dlq_subject,
        log=logger,
    )


def _host(app) -> SimpleNamespace:
    host = getattr(app.state, HOST_ATTR, None)
    if not isinstance(host, SimpleNamespace):
        host = SimpleNamespace(state=SimpleNamespace())
        setattr(app.state, HOST_ATTR, host)
    return host


def hears_execution(app) -> bool:
    """Whether the durable on execution's stream is running on a connected broker, so that
    a sign of work sent now arrives (RES-PROGRESS-4)."""
    state = _host(app).state
    task = getattr(state, SUBSCRIPTIONS[0].task_attr, None)
    connection = getattr(state, "nats", None)
    return (
        task is not None and not task.done() and connection is not None and connection.is_connected
    )


async def start_activity_consumer(app) -> bool:
    """Start the durable on the shared runtime; True when it runs, False when the
    start was left to the runtime's background retry (already logged)."""
    from app.database import AsyncSessionLocal

    async def _process(msg, js, subscription: DurableSubscription) -> None:
        await process_message(msg, js, AsyncSessionLocal, dlq_subject=subscription.dlq_subject)

    return await run_durable_consumer(
        _host(app),
        url=settings.nats_url,
        subscriptions=SUBSCRIPTIONS,
        max_deliver=NATS_MAX_DELIVER,
        ack_wait=NATS_ACK_WAIT_SECONDS,
        fetch_timeout=NATS_FETCH_TIMEOUT_SECONDS,
        process_message=_process,
        log=logger,
        started_line="NATS consumers started (execution and inventory activity)",
    )


async def stop_activity_consumer(app) -> None:
    """Stop the start retry, the loop, and the consumer's own connection; nothing when
    the consumer was never started."""
    host = getattr(app.state, HOST_ATTR, None)
    if isinstance(host, SimpleNamespace):
        await stop_durable_consumer(host, subscriptions=SUBSCRIPTIONS, log=logger)
