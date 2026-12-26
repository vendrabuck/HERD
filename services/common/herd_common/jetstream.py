"""Shared JetStream stream-declaration helpers.

`ensure_stream` is an add-or-update helper for the service that OWNS a
stream's configuration. Three call sites (reservations' `HERD_RESERVATIONS`,
execution's `HERD_HEALTH` and `HERD_DLQ`) each called
`js.add_stream(name, subjects)` directly. That is idempotent only when the
existing stream's configuration matches exactly: `add_stream` against a
stream that already exists with a DIFFERENT configuration raises rather than
returning it. Adding a `max_age` retention cap to a stream that was
originally created without one (an upgraded-in-place `make prod` stack, issue
#620) is exactly that case, so a naive `add_stream` would turn a routine
config change into a boot failure. `ensure_stream` tries `add_stream` first
and falls back to `update_stream` only when the server reports the specific
"stream name already in use with a different configuration" error; any other
failure propagates unchanged.

`ensure_stream_exists` is for a CONSUMER that shares a stream it does not
own (integration's, notifications', and execution's NATS consumers, which
each unconditionally declared a stream on every boot). Once the owning
producer's `ensure_stream` call applies a `max_age`, a consumer that also
called `add_stream` with its own (max-age-less) config would hit the same
in-use error on every boot, and if it also fell back to `update_stream` it
would fight the producer, flipping the config back and forth on alternating
restarts. `ensure_stream_exists` never writes a config over an existing
stream: it checks presence with `stream_info` and only calls `add_stream`
(with no `max_age`) when the stream is genuinely missing. In the normal boot
order the owning producer creates the stream with its real config first, so
a consumer's `stream_info` finds it and never reaches `add_stream` at all;
the no-`max_age` fallback config exists only for the case where a consumer
starts before its stream's producer.

`connect_nats` (issue #1083) is the one NATS connect every service uses: a
bounded first connect that raises, then unlimited reconnects once connected.

`log_consumer_connect_failure`, `log_consumer_setup_failure`, and
`log_consumer_stream_check_failure` (issue #1418) are the startup warnings of
the three consumer services (execution, notifications, integration), written
once so the services cannot drift apart. Each says what failed and what
follows, and carries the exception class name only (plus a JetStream API
error's integer `err_code` on the setup and stream-check lines), never its text,
a server description, or the NATS URL (a URL can hold credentials).

`ensure_consumer`, `nak_delay`, and `parse_nak_backoff_schedule` are issue
#895's helpers: the durable-config upgrade path, and the NAK-delay schedule
every consumer's transient-error branch consults so a bare `msg.nak()` no
longer redelivers immediately (see each function's docstring).

`run_durable_consumer` and `stop_durable_consumer` (issue #1350) are THE
durable pull-consumer runtime: connect, ensure each durable, bind it, run one
fetch loop per durable with the heartbeat batch, and retry a failed first
connect or setup in the background with a capped backoff until it succeeds or
the service stops, logging a reminder every few minutes while it keeps failing.
`process_durable_message` is its per-message step (poison
to the dead-letter subject, ack, NAK with the schedule's delay, dead-letter at
`max_deliver`, and a `PermanentMessageError` dead-lettered on any delivery).
Integration and notifications run on it; execution still carries its own copy
of the loop and the startup warnings above that say nothing retries, until it
adopts the runtime.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Annotated, Any

from nats.js.api import ConsumerConfig, StreamConfig
from nats.js.errors import APIError, BadRequestError, NotFoundError
from pydantic import AfterValidator, Field

from herd_common.background_tasks import await_stopped_task, log_task_crash

logger = logging.getLogger(__name__)

# The type of `NATS_STREAM_MAX_AGE_SECONDS` (issue #1762), which every stream-owning
# service (reservations, execution) reads from the same variable and passes to
# `ensure_stream`: a whole number of seconds from 0 (no cap) to
# MAX_STREAM_MAX_AGE_SECONDS. The server refuses a negative max age, so the stream
# is never created on a fresh broker and every event for it stays in the outbox.
# The client sends the value as whole nanoseconds, and the server reads it into a
# signed 64-bit duration: the maximum is the largest whole number of seconds whose
# nanoseconds fit, (2**63 - 1) // 10**9, about 292 years. No floor above 0 (issue
# #1763): a very small max age is taken as written, and a message can then expire
# before a consumer that is down reads it.
MAX_STREAM_MAX_AGE_SECONDS = (2**63 - 1) // 10**9
StreamMaxAgeSeconds = Annotated[int, Field(ge=0, le=MAX_STREAM_MAX_AGE_SECONDS)]

# Default NAK-delay schedule (seconds), matching the original hardcoded
# `backoff=[1, 5, 15, 60, 120]` every consumer used to pass to ConsumerConfig
# before issue #895 found that JetStream silently replaces `ack_wait` with
# `backoff[0]` whenever `backoff` is set, and that `backoff` only times
# ack-timeout redeliveries, never a NAK (a bare `msg.nak()` redelivers
# immediately). This tuple is the fallback default for each service's
# NATS_NAK_BACKOFF_SECONDS setting, not itself read at runtime.
DEFAULT_NAK_BACKOFF_SECONDS = (1, 5, 15, 60, 120)

# JetStream API error code for "stream name already in use with a different
# configuration" (server-side constant `JSStreamNameExistErr` in
# nats-server's `jetstream_errors_generated.go`). Confirmed against the
# nats-server source, not guessed: HTTP status 400 (surfaced by nats-py as
# `BadRequestError`), err_code 10058.
JS_STREAM_NAME_IN_USE = 10058


def decode_event_object(data: bytes) -> dict | None:
    """Decode a consumed message body into an event dict, or None for poison.

    Every consumer treats an undecodable body as poison (DLQ plus ack). A body
    that decodes to valid JSON that is NOT an object (`null`, `5`, `[1]`) is
    poison too (issue #1074): every handler, `event_dedupe_key`, and each
    consumer's own error branch read it with `.get`, so before this check the
    AttributeError escaped the consumer with the message never settled and,
    after max_deliver, dropped with no DLQ copy.
    """
    try:
        event = json.loads(data.decode())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return event if isinstance(event, dict) else None


# Bounded INITIAL connect (issue #1083). nats-py treats a negative
# `max_reconnect_attempts` as "retry forever" for the first connection too
# (the `while True` loop in `Client.connect` continues on NoServersError), so
# `nats.connect(url, max_reconnect_attempts=-1)` against a broker that is down
# at boot never returns and never raises, and a lifespan awaiting it never
# finishes starting. `connect_nats` makes at most this many attempts, spaced
# by NATS_RECONNECT_TIME_WAIT_SECONDS, before raising, so each caller's
# logged-and-continue branch is reachable. Note nats-py reads 0 as unlimited
# too (its pool only discards a server when the cap is > 0), so the bound
# must be at least 1.
NATS_INITIAL_CONNECT_ATTEMPTS = 5
NATS_RECONNECT_TIME_WAIT_SECONDS = 2

# What nats-py logs for an asynchronous error when the caller passes no
# `error_cb` (its `_default_error_callback`): this line at ERROR on this logger,
# with the exception's traceback. During a first connect it is logged for every
# failed try, about six times per `connect_nats` call against a refused port.
NATS_CLIENT_LOGGER = "nats.aio.client"
NATS_CLIENT_ERROR_LINE = "nats: encountered error"


async def connect_nats(
    url: str,
    *,
    initial_attempts: int | None = None,
    reconnect_time_wait: float | None = None,
    quiet_first_connect: bool = False,
):
    """Connect to NATS with a bounded first connect and unlimited reconnects.

    The first connection is tried at most `initial_attempts` times (plus the
    first try) and then raises the client's own error (`NoServersError`), so
    the caller can log and continue without the broker. Once a connection is
    ESTABLISHED, the client's reconnect cap is switched to -1 (never give up):
    the durable consumers and the outbox relays depend on that connection
    recovering after a broker restart, which the default 60-attempt cap would
    eventually abandon. nats-py reads `options["max_reconnect_attempts"]` on
    every reconnect pass, so the change applies to every later reconnect.

    `quiet_first_connect` (issue #1350, for the durable-consumer runtime's
    background retry only) hands nats-py an `error_cb` that logs nothing while
    this call is connecting, so a retried connect does not log the client's
    `nats: encountered error` traceback for each failed try; once the
    connection is established the callback logs exactly what the client's own
    default does (`NATS_CLIENT_ERROR_LINE` at ERROR on `NATS_CLIENT_LOGGER`,
    with the traceback). Left False, no `error_cb` is passed at all.

    Omitted arguments read the module constants at CALL time, so a test can
    shorten the bound by patching them.
    """
    if initial_attempts is None:
        initial_attempts = NATS_INITIAL_CONNECT_ATTEMPTS
    if reconnect_time_wait is None:
        reconnect_time_wait = NATS_RECONNECT_TIME_WAIT_SECONDS
    if initial_attempts < 1:
        raise ValueError("initial_attempts must be at least 1 (nats-py reads 0 as unlimited)")
    import nats

    callbacks: dict[str, Callable[[Exception], Awaitable[None]]] = {}
    established = False
    if quiet_first_connect:

        async def _error_cb(exc: Exception) -> None:
            if established:
                logging.getLogger(NATS_CLIENT_LOGGER).error(NATS_CLIENT_ERROR_LINE, exc_info=exc)

        callbacks["error_cb"] = _error_cb

    nc = await nats.connect(
        url,
        max_reconnect_attempts=initial_attempts,
        reconnect_time_wait=reconnect_time_wait,
        **callbacks,
    )
    established = True
    nc.options["max_reconnect_attempts"] = -1
    return nc


# Consumer startup warnings (issue #1418). A consumer service that fails to
# start a durable keeps serving its API. The three lines below are execution's,
# whose own start does not retry the connect or the setup in that process; the
# durable-consumer runtime further down (issue #1350, integration and
# notifications) retries both and logs its own lines, which say so. The
# streams use limits retention, so a message
# published meanwhile stays on its stream until the stream's max age
# (NATS_STREAM_MAX_AGE_SECONDS) passes, and a durable, existing or created at
# the restart, reads every message it has not acked that the stream still
# holds. So each line says the events wait, up to the max age, and are
# processed after a restart (the runtime's lines: once the consumers start);
# none says they are not delivered. WARNING, not
# ERROR, as for reservations' RES-EVENT-5 lines: the service keeps serving and
# the backlog is delayed, not dropped, while the restart comes within the max
# age.


def _durable_names(durables: Sequence[str]) -> str:
    return ", ".join(durables) if durables else "none"


def _error_label(exc: BaseException) -> str:
    """The exception's class name, plus the JetStream `err_code` of an
    `APIError` that carries an integer one (`NotFoundError, err_code=10059`).
    Never the description or any other text the server sent."""
    name = type(exc).__name__
    err_code = getattr(exc, "err_code", None) if isinstance(exc, APIError) else None
    if isinstance(err_code, int) and not isinstance(err_code, bool):
        return f"{name}, err_code={err_code}"
    return name


def log_consumer_connect_failure(
    log: logging.Logger, exc: BaseException, *, not_running: Sequence[str]
) -> None:
    """Log that `connect_nats` raised, so the durables `not_running` never start.

    For a start that does not retry (execution's); `run_durable_consumer` logs
    `log_consumer_connect_retry` instead."""
    log.warning(
        "NATS connect failed (%s); not running: %s. Nothing retries the connect, so "
        "these consumers start only when the service is restarted with the broker "
        "reachable; events published to their streams meanwhile wait there, kept up "
        "to each stream's max age, and are processed after that restart",
        type(exc).__name__,
        _durable_names(not_running),
    )


def log_consumer_setup_failure(
    log: logging.Logger,
    exc: BaseException,
    *,
    durable: str,
    stream: str,
    not_running: Sequence[str],
    running: Sequence[str],
) -> None:
    """Log that setting up `durable` on `stream` raised after a good connect.

    `not_running` lists the failed durable and every durable the start did not
    reach; `running` lists the durables whose loops were already started and
    keep running. For a start that does not retry (execution's);
    `run_durable_consumer` logs `log_consumer_setup_retry` instead.
    """
    log.warning(
        "NATS consumer setup failed for durable %s on stream %s (%s); not running: "
        "%s; still running: %s. The connection is kept, but nothing retries the "
        "setup, so a consumer that is not running starts only when the service is "
        "restarted; events published to its stream meanwhile wait there, kept up to "
        "the stream's max age, and are processed after that restart",
        durable,
        stream,
        _error_label(exc),
        _durable_names(not_running),
        _durable_names(running),
    )


def log_consumer_stream_check_failure(
    log: logging.Logger, exc: BaseException, *, stream: str
) -> None:
    """Log that `ensure_stream_exists` raised for `stream`; the setup goes on."""
    log.warning(
        "JetStream stream %s could not be checked or created (%s); the consumer "
        "setup on it goes ahead, and fails if the stream is missing",
        stream,
        _error_label(exc),
    )


async def ensure_stream(
    js,
    *,
    name: str,
    subjects: list[str],
    max_age_seconds: float | None,
) -> None:
    """Create `name` if it does not exist, else update it to match.

    `max_age_seconds` is seconds, matching `StreamConfig.max_age`'s Python-API
    unit (the nats-py client converts to nanoseconds when it serializes the
    request); 0 or None both mean no retention cap, since the client encodes
    an absent `max_age` as 0 on the wire and the server treats 0 as unbounded.
    """
    config = StreamConfig(
        name=name,
        subjects=subjects,
        max_age=max_age_seconds or None,
    )
    try:
        await js.add_stream(config)
        logger.info("JetStream stream %s created", name)
    except BadRequestError as exc:
        if exc.err_code != JS_STREAM_NAME_IN_USE:
            raise
        await js.update_stream(config)
        logger.info("JetStream stream %s updated", name)


async def ensure_stream_exists(js, *, name: str, subjects: list[str]) -> None:
    """Confirm `name` exists; create it with no `max_age` only if missing.

    For a consumer that does not own the stream's configuration (see the
    module docstring). Never calls `update_stream`: an existing stream, with
    whatever config its owning producer applied, is left untouched. Any
    exception from `stream_info` other than `NotFoundError` propagates
    unchanged, as does any exception from the fallback `add_stream`.
    """
    try:
        await js.stream_info(name)
    except NotFoundError:
        await js.add_stream(StreamConfig(name=name, subjects=subjects))
        logger.info("JetStream stream %s created", name)


async def ensure_consumer(
    js, *, stream: str, subject: str, durable: str, config: ConsumerConfig
) -> None:
    """Create or update the durable consumer `durable` on `stream` to match
    `config`, in place, then leave `config` ready for a following
    `js.pull_subscribe(subject, durable=durable, config=config)` call.

    Why this exists (issue #895): `nats.js.client.JetStreamContext.pull_subscribe`
    only creates a consumer when one is NOT already found by
    `consumer_info(stream, durable)`; if the durable already exists it skips
    `add_consumer` entirely and just binds to whatever config is already on
    the server. On a persistent NATS volume (`make prod` mounts `nats-data`),
    that means a code change to a durable's `ConsumerConfig` (for example,
    this issue's `backoff` removal) would never reach an already-provisioned
    consumer: the old config, `backoff` included, would silently persist
    across every future deploy.

    `js.add_consumer(stream, config=config)` does not have that problem: it
    is itself a create-or-update call, and updating a durable's `ack_wait`
    or clearing its `backoff` are compatible field changes, not the
    "consumer already exists" (err_code 10148) conflict a change to an
    immutable field (deliver_policy, filter_subject, ...) would raise.
    Proven live against nats-server 2.10.29 on a throwaway stream (never
    HERD_RESERVATIONS/HERD_HEALTH): a durable created with
    `backoff=[1, 5, 15, 60, 120]` reported back `ack_wait=1.0` (the server
    substitutes `backoff[0]`); calling `add_consumer` again for the SAME
    durable with `backoff` cleared and `ack_wait=30` updated that durable in
    place to report `ack_wait=30.0`, `backoff=None`.

    Call this before `pull_subscribe`, not instead of it: `pull_subscribe`
    still does the actual inbox setup and subscription binding
    (`pull_subscribe_bind`); by the time it runs, `consumer_info` finds the
    consumer this call just created or updated, so it skips its own
    `add_consumer` and only binds, exactly the do-nothing-extra path it takes
    for any pre-existing durable today.

    Mutates `config.name`, `config.durable_name`, and (only when neither is
    already set) `config.filter_subject`, mirroring exactly what
    `pull_subscribe`'s own creation branch does; reads use `getattr` with a
    default so a minimal test double need not define every ConsumerConfig
    attribute.
    """
    config.name = durable
    config.durable_name = durable
    if not getattr(config, "filter_subjects", None) and not getattr(config, "filter_subject", None):
        config.filter_subject = subject
    await js.add_consumer(stream, config=config)


def nak_delay(num_delivered: int | None, schedule: Sequence[float]) -> float:
    """Map a message's `msg.metadata.num_delivered` (the delivery count
    including the attempt that just failed) to the NAK delay to request for
    the next redelivery, per issue #895's fix: `await
    msg.nak(delay=nak_delay(num_delivered, schedule))` in place of a bare
    `await msg.nak()`, which JetStream would otherwise redeliver
    immediately.

    Delivery 1 failing maps to `schedule[0]`, delivery 2 to `schedule[1]`,
    and so on; a `num_delivered` at or past `len(schedule)` clamps to
    `schedule[-1]` rather than raising, since `max_deliver` (not this
    function) is what bounds how many deliveries actually occur. A missing
    or non-positive `num_delivered` (no metadata, or a test double that
    omits it) falls back to `schedule[0]`, the same first-delivery delay.

    Raises ValueError if `schedule` is empty; there is no sane delay to
    return for an empty schedule, and silently returning 0 would reintroduce
    this issue's immediate-redelivery bug by another path.
    """
    if not schedule:
        raise ValueError("NATS NAK backoff schedule must not be empty")
    if not num_delivered or num_delivered < 1:
        index = 0
    else:
        index = min(num_delivered - 1, len(schedule) - 1)
    return schedule[index]


def parse_nak_backoff_schedule(value: object) -> list[int]:
    """Parse a NATS NAK-delay schedule (issue #895) from a comma-separated
    string (an env var's raw form, e.g. "1,5,15,60,120").

    Used twice per service: once by `NakBackoffSchedule`, the type of each
    service's `NATS_NAK_BACKOFF_SECONDS` Settings field, purely to VALIDATE
    and normalize (empty entries, non-integers, and negative values all
    raise ValueError with a message naming the offending entry) before
    re-joining into the field's stored, normalized string, and again at
    consumer-module import time to turn that field's validated string into
    the `list[int]` `nak_delay` needs. One shared function so every
    consumer (execution, notifications, integration, reservations) validates and
    parses identically instead of carrying its own copy.

    A value that is not a str (a number, list, object, boolean, None, or bytes)
    raises ValueError naming its type, not the value (issue #1872), so a caller
    that hands the parser raw input from a pydantic validator still gets a
    ValidationError located at its field instead of an AttributeError.
    """
    if not isinstance(value, str):
        raise ValueError(
            "NATS NAK backoff schedule must be text, a comma-separated list of "
            f"non-negative integers such as '1,5,15,60,120', not {type(value).__name__}"
        )
    parts = [p.strip() for p in value.split(",")]
    if not parts or any(p == "" for p in parts):
        raise ValueError(
            "NATS NAK backoff schedule must be a non-empty comma-separated list "
            "of non-negative integers, e.g. '1,5,15,60,120'"
        )
    schedule: list[int] = []
    for part in parts:
        try:
            seconds = int(part)
        except ValueError:
            raise ValueError(
                f"NATS NAK backoff schedule entry {part!r} is not an integer"
            ) from None
        if seconds < 0:
            raise ValueError(f"NATS NAK backoff schedule entry {part!r} must be non-negative")
        schedule.append(seconds)
    return schedule


# Smallest ack_wait a consumer may be configured with (issue #944). The
# heartbeat runs at half of it, and a sub-second heartbeat interval would be
# noise, not a safety margin; each service's NATS_ACK_WAIT_SECONDS Settings
# field refuses anything lower at load.
MIN_ACK_WAIT_SECONDS = 2


def validate_ack_wait_seconds(value: int) -> int:
    """Settings-time check for a consumer's `nats_ack_wait_seconds` (issue
    #944): returns `value` unchanged, or raises ValueError naming the minimum and
    never the refused value (issue #1944: reservations' RES-CONFIG-1 refuses without
    quoting it). Shared so execution, notifications, integration, and reservations
    refuse the same way."""
    if value < MIN_ACK_WAIT_SECONDS:
        raise ValueError(f"NATS_ACK_WAIT_SECONDS must be at least {MIN_ACK_WAIT_SECONDS} seconds")
    return value


def heartbeat_interval(ack_wait_seconds: float) -> float:
    """The in-progress heartbeat cadence for a consumer whose ack_wait is
    `ack_wait_seconds`: always HALF of it (issue #944), derived here and
    nowhere else so no consumer can drift from the rule. Half leaves margin for
    a late heartbeat while still resetting the ack timer well before it
    expires. True division on purpose: a 3 s ack_wait gives 1.5 s, never an
    integer floor that could reach 0 and spin."""
    return ack_wait_seconds / 2


def _normalized_nak_schedule(value: str) -> str:
    return ",".join(str(n) for n in parse_nak_backoff_schedule(value))


# The types of `NATS_NAK_BACKOFF_SECONDS` (issue #895) and `NATS_ACK_WAIT_SECONDS`
# (issue #944), which execution, notifications, integration, and reservations read from
# the same variables. After-validators (issue #1872): pydantic refuses a value of the
# wrong type first, with a ValidationError located at the field, so the parser sees only
# a str. The schedule is stored normalized; a consumer module parses it again into the
# `list[int]` `nak_delay` reads.
NakBackoffSchedule = Annotated[str, AfterValidator(_normalized_nak_schedule)]
AckWaitSeconds = Annotated[int, AfterValidator(validate_ack_wait_seconds)]


async def keep_messages_alive(messages: list, interval: float) -> None:
    """Reset ack_wait on every still-in-flight message until it is settled.

    The ONE heartbeat implementation every durable consumer shares (issue #317
    for execution, issue #911 for integration and notifications). Runs
    concurrently with the sequential processing of a fetched batch. Each cycle
    sends work-in-progress to every message still in `messages`; the caller
    removes a message as soon as it is acked/naked, so heartbeating stops for
    settled messages. in_progress failures are swallowed: a heartbeat is
    best-effort and must never wedge the consumer. The task never ends on its
    own; the caller cancels it. `interval` must stay strictly below the
    consumer's ack_wait (use `heartbeat_interval`).
    """
    while True:
        await asyncio.sleep(interval)
        for msg in list(messages):
            try:
                await msg.in_progress()
            except Exception:
                logger.debug("in_progress heartbeat failed; continuing", exc_info=True)


async def process_batch_with_heartbeat(
    msgs: list,
    process_one: Callable[[object], Awaitable[object]],
    interval: float,
) -> None:
    """Run `process_one(msg)` for each fetched message in order while
    `keep_messages_alive` heartbeats every message that is not yet settled
    (the one running AND any queued behind it).

    A message leaves the in-flight list as soon as its `process_one` returns
    or raises, so its heartbeat stops. `process_one` is expected to ack or nak
    (or dead-letter) the message itself; an exception it raises is logged and
    the batch continues. The heartbeat task is always cancelled and awaited on
    the way out, including when the caller is cancelled mid-message, so no
    task leaks.
    """
    in_flight = list(msgs)
    heartbeat = asyncio.create_task(keep_messages_alive(in_flight, interval))
    try:
        for msg in msgs:
            try:
                await process_one(msg)
            except Exception:
                logger.error("Unexpected error processing NATS message", exc_info=True)
            finally:
                try:
                    in_flight.remove(msg)
                except ValueError:
                    pass
    finally:
        heartbeat.cancel()
        # gather (not a bare await inside try/except CancelledError): a cancel
        # aimed at THIS task while it waits here must still propagate, whereas
        # catching CancelledError would swallow it and leave the consumer loop
        # running after stop_nats_consumer cancelled it.
        await asyncio.gather(heartbeat, return_exceptions=True)


# --- The durable pull-consumer runtime (issue #1350) ---------------------------


class PermanentMessageError(RuntimeError):
    """A handler failure that every delivery of the message would repeat (issue #1822).

    `process_durable_message` dead-letters and acks a message whose handler raises
    it, on the delivery it is raised, instead of NAKing it through the schedule to
    `max_deliver`. A handler raises it only for a failure that depends on the
    message alone (for example the database refusing a value built from it); a
    failure a retry may heal is raised as any other exception. Its text must name
    no value from the message: it is logged."""


async def publish_to_dlq(js, payload: bytes, *, subject: str, log: logging.Logger) -> None:
    """Publish `payload` to the dead-letter `subject`. Never raises: a failed
    publish is logged on `log` and the caller still acks the message."""
    try:
        await js.publish(subject, payload)
    except Exception:
        log.error("Failed to publish to NATS DLQ subject %s", subject, exc_info=True)


async def process_durable_message(
    msg,
    js,
    handle: Callable[[dict, Any], Awaitable[object]],
    *,
    max_deliver: int,
    nak_schedule: Sequence[float],
    dlq_subject: str,
    log: logging.Logger,
) -> str:
    """Settle one consumed message. Returns 'ack', 'nak', or 'dlq'.

    - A body that is not a JSON object (`decode_event_object` answers None) is
      poison: published to `dlq_subject` and acked before `handle` runs.
    - `handle(event, msg)` returning acks the message.
    - `handle` raising `PermanentMessageError` dead-letters the message and acks
      it on that delivery, whatever its count (issue #1822).
    - `handle` raising any other `Exception` at delivery `max_deliver` or later
      dead-letters the message and acks it; earlier, it NAKs with
      `nak_delay(num_delivered, nak_schedule)` (issue #895: a bare `msg.nak()`
      would redeliver immediately).

    A dead-letter publish that fails is logged and the message is still acked
    (`publish_to_dlq`). Every line goes to `log`, the service's own logger, with
    the `action` extras `nats_poison_message`, `nats_dlq_permanent`,
    `nats_dlq_exhausted`, and `nats_message_nak`. A `CancelledError` from `handle`
    propagates unsettled.
    """
    event_data = decode_event_object(msg.data)
    if event_data is None:
        log.error(
            "Poison message on stream; routing to DLQ",
            extra={
                "action": "nats_poison_message",
                "size": len(msg.data),
                "dlq_subject": dlq_subject,
            },
        )
        await publish_to_dlq(js, msg.data, subject=dlq_subject, log=log)
        await msg.ack()
        return "dlq"

    try:
        await handle(event_data, msg)
    except PermanentMessageError as exc:
        log.error(
            "Permanent error processing NATS message; routing to DLQ on this delivery (no retry)",
            extra={
                "action": "nats_dlq_permanent",
                "delivered": getattr(getattr(msg, "metadata", None), "num_delivered", 1) or 1,
                "event": event_data.get("event"),
                "dlq_subject": dlq_subject,
            },
            exc_info=exc,
        )
        await publish_to_dlq(js, msg.data, subject=dlq_subject, log=log)
        await msg.ack()
        return "dlq"
    except Exception as exc:
        num_delivered = getattr(getattr(msg, "metadata", None), "num_delivered", 1) or 1
        if num_delivered >= max_deliver:
            log.error(
                "Message exhausted max_deliver; routing to DLQ",
                extra={
                    "action": "nats_dlq_exhausted",
                    "delivered": num_delivered,
                    "event": event_data.get("event"),
                    "dlq_subject": dlq_subject,
                },
                exc_info=exc,
            )
            await publish_to_dlq(js, msg.data, subject=dlq_subject, log=log)
            await msg.ack()
            return "dlq"
        delay = nak_delay(num_delivered, nak_schedule)
        log.warning(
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


async def process_durable_batch(
    msgs: list,
    js,
    subscription: DurableSubscription,
    process_message: Callable[[Any, Any, DurableSubscription], Awaitable[object]],
    *,
    ack_wait: float,
) -> None:
    """THE batch step of `run_durable_consumer`'s loops: run
    `process_message(msg, js, subscription)` for each fetched message in order,
    through `process_batch_with_heartbeat` at `heartbeat_interval(ack_wait)`
    (issues #911 and #944), so every message not yet settled, the running one
    and any queued behind it, gets `in_progress` at half the durable's
    `ack_wait` and a slow handler never reaches it."""

    async def _one(msg) -> None:
        await process_message(msg, js, subscription)

    await process_batch_with_heartbeat(msgs, _one, heartbeat_interval(ack_wait))


@dataclass(frozen=True)
class DurableSubscription:
    """One durable pull consumer the runtime starts: the stream it reads, its
    filter subject, its durable name, its dead-letter subject, and the
    `app.state` attribute that holds its loop task. The durable name and the
    subject are what the server knows the consumer by: renaming either on a
    live deployment replays or orphans its backlog."""

    stream: str
    subject: str
    durable: str
    dlq_subject: str
    task_attr: str


# The background retry of a failed first connect or consumer setup (issue
# #1350, decided on #1593): the first retry waits CONSUMER_START_RETRY_FIRST_SECONDS
# after the failed attempt, each later one twice the previous wait, capped at
# CONSUMER_START_RETRY_MAX_SECONDS, forever until it succeeds or the service
# stops. Read at CALL time, so a test can shorten them by patching. Each retried
# connect is itself `connect_nats`'s bounded attempt (about 10 seconds against a
# refused port), which adds to the wait. While the start keeps failing, the
# first failed attempt at least CONSUMER_START_RETRY_REMINDER_SECONDS after the
# first failure, or after the previous reminder, logs one reminder line, so the
# log still says the consumers are down after the once-per-class lines have
# rotated away.
CONSUMER_START_RETRY_FIRST_SECONDS = 1
CONSUMER_START_RETRY_MAX_SECONDS = 60
CONSUMER_START_RETRY_REMINDER_SECONDS = 300
CONSUMER_START_RETRY_TASK_ATTR = "nats_consumer_retry_task"
CONSUMER_START_RETRY_TASK_NAME = "NATS consumer start retry"


def consumer_start_retry_delays(first: float, cap: float) -> Iterator[float]:
    """The waits before each retry: `first`, then doubled each time, never
    above `cap`, without end (`1, 2, 4, ..., 32, 60, 60, ...` for 1 and 60).
    Raises ValueError, before yielding anything, unless 0 < first <= cap."""
    if not 0 < first <= cap:
        raise ValueError("the consumer start retry needs 0 < first delay <= cap")

    def _delays() -> Iterator[float]:
        delay = first
        while True:
            yield delay
            delay = min(delay * 2, cap)

    return _delays()


def log_consumer_connect_retry(
    log: logging.Logger,
    exc: BaseException,
    *,
    not_running: Sequence[str],
    first_delay: float,
    max_delay: float,
    reminder: float,
) -> None:
    """The runtime's line for a failed connect: the durables `not_running`
    start once a background retry connects."""
    log.warning(
        "NATS connect failed (%s); not running: %s. The start is retried in this "
        "process at intervals that start at %gs and double up to %gs, until it "
        "succeeds or the service stops; a later attempt that fails the same way is "
        "not logged again, but while the start keeps failing a reminder is logged at "
        "the first failed attempt %gs or more after the first failure or the last "
        "reminder; events published to their streams meanwhile wait there, kept up "
        "to each stream's max age, and are processed once these consumers start",
        type(exc).__name__,
        _durable_names(not_running),
        first_delay,
        max_delay,
        reminder,
    )


def log_consumer_setup_retry(
    log: logging.Logger,
    exc: BaseException,
    *,
    durable: str,
    stream: str,
    not_running: Sequence[str],
    running: Sequence[str],
    first_delay: float,
    max_delay: float,
    reminder: float,
) -> None:
    """The runtime's line for a setup of `durable` on `stream` that raised
    after a good connect; the setup of every durable `not_running` is retried."""
    log.warning(
        "NATS consumer setup failed for durable %s on stream %s (%s); not running: "
        "%s; still running: %s. The connection is kept, and the setup of each "
        "consumer not running is retried in this process at intervals that start at "
        "%gs and double up to %gs, until it succeeds or the service stops; a later "
        "attempt that fails the same way is not logged again, but while the start "
        "keeps failing a reminder is logged at the first failed attempt %gs or more "
        "after the first failure or the last reminder; events published to their "
        "streams meanwhile wait there, kept up to each stream's max age, and are "
        "processed once these consumers start",
        durable,
        stream,
        _error_label(exc),
        _durable_names(not_running),
        _durable_names(running),
        first_delay,
        max_delay,
        reminder,
    )


def log_consumer_start_reminder(
    log: logging.Logger,
    exc: BaseException,
    *,
    not_running: Sequence[str],
    elapsed_seconds: float,
) -> None:
    """The runtime's periodic line while its start retry keeps failing: the
    durables `not_running`, the whole seconds since the first failed attempt,
    and the class name of the latest attempt's error."""
    log.warning(
        "NATS consumers still not running %d seconds after the first failed start: "
        "%s. The latest attempt failed (%s); the start is still retried in this process",
        int(elapsed_seconds),
        _durable_names(not_running),
        type(exc).__name__,
    )


async def run_durable_consumer(
    app: Any,
    *,
    url: str,
    subscriptions: Sequence[DurableSubscription],
    max_deliver: int,
    ack_wait: float,
    fetch_timeout: float,
    process_message: Callable[[Any, Any, DurableSubscription], Awaitable[object]],
    log: logging.Logger,
    started_line: str,
    retry_first_seconds: float | None = None,
    retry_max_seconds: float | None = None,
    retry_reminder_seconds: float | None = None,
    retry_sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    fetch_error_sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Start the durable pull consumers `subscriptions` on one NATS connection.

    THE runtime of every converted consumer service (issue #1350). One start
    attempt runs inline: `connect_nats(url)` (bounded, issue #1083), stored on
    `app.state.nats`; then, in order, for each durable: `ensure_stream_exists`
    (a failure is logged and the setup goes on), `ensure_consumer` with
    `ConsumerConfig(max_deliver=max_deliver, ack_wait=ack_wait)` (issue #895),
    `pull_subscribe`, and a loop task stored on `app.state.<task_attr>`. The
    first setup that raises stops the attempt there; durables already running
    keep running and the connection is kept.

    Each loop fetches ONE message per pull (issue #648) with `fetch_timeout`; an
    empty wait fetches again, and any other fetch error is logged and waits
    `fetch_timeout` (through `fetch_error_sleep`) before the next fetch, so a
    fetch that keeps failing is not a hot loop of warnings (an established
    connection reconnects by itself). Each fetched batch runs through
    `process_batch_with_heartbeat` at `heartbeat_interval(ack_wait)`, the same
    `ack_wait` the durable is configured with, calling
    `process_message(msg, js, subscription)` per message
    (`process_durable_batch`); whatever it raises is logged and the loop goes on.

    Returns True when every durable runs after the inline attempt; the
    `started_line` is logged at INFO. Otherwise it logs
    `log_consumer_connect_retry` or `log_consumer_setup_retry`, starts the
    background retry on `app.state.nats_consumer_retry_task`, and returns
    False: the retry waits `consumer_start_retry_delays` between attempts
    (through `retry_sleep`), starting over at the first delay after an attempt
    that connected or started a durable, retries only the connect if there is
    no connection and only the durables not running, and logs `started_line`
    once every durable runs. A retried connect passes
    `quiet_first_connect=True` to `connect_nats`, so nats-py does not log its
    traceback for each failed try of it; the inline connect does not. A failure
    line is logged once per attempt class (the step, the durable or stream, and
    the error's label): a later attempt that fails the same way logs no failure
    line. While the retry keeps failing, the first failed attempt at least
    `retry_reminder_seconds` (by `clock`) after the inline failure or the
    previous reminder logs `log_consumer_start_reminder`. Every line carries the
    exception's class name only (plus a JetStream API error's integer
    `err_code` on the setup and stream-check lines), never its text or the URL.

    Raises ValueError, before any attempt, unless
    0 < retry_first_seconds <= retry_max_seconds and retry_reminder_seconds > 0.
    Otherwise no `Exception` raised by the connect or the setup escapes it; a
    `CancelledError` raised by the inline attempt propagates and starts no
    retry. Call once per app, and pair with `stop_durable_consumer`.
    """
    if retry_first_seconds is None:
        retry_first_seconds = CONSUMER_START_RETRY_FIRST_SECONDS
    if retry_max_seconds is None:
        retry_max_seconds = CONSUMER_START_RETRY_MAX_SECONDS
    if retry_reminder_seconds is None:
        retry_reminder_seconds = CONSUMER_START_RETRY_REMINDER_SECONDS
    # Validates the schedule now, before any attempt, rather than in the retry task.
    consumer_start_retry_delays(retry_first_seconds, retry_max_seconds)
    if not retry_reminder_seconds > 0:
        raise ValueError("the consumer start retry reminder needs a positive interval")

    # Resolved at call time, as each service's start used to, so a test that
    # installs stand-ins for these modules is honored.
    import nats
    from nats.js.api import ConsumerConfig

    fetch_wait_errors = (nats.errors.TimeoutError, asyncio.TimeoutError)
    durables = [subscription.durable for subscription in subscriptions]
    running: list[str] = []
    logged: set[tuple[str, str | None, str]] = set()
    connection = None

    def _first_time(key: tuple[str, str | None, str]) -> bool:
        """Whether a line of this attempt class has not been logged yet."""
        if key in logged:
            return False
        logged.add(key)
        return True

    async def _consume(js, psub, subscription: DurableSubscription) -> None:
        while True:
            try:
                # batch is deliberately 1: nats-py's multi-message fetch holds
                # already-received messages until the batch fills or the deadline
                # expires, which added up to `fetch_timeout` of latency to every
                # event (issue #648); the batch=1 path returns the first message
                # immediately. Do not "optimize" this back to a batch without a
                # pull API that returns partial batches promptly.
                msgs = await psub.fetch(1, timeout=fetch_timeout)
            except asyncio.CancelledError:
                raise
            except fetch_wait_errors:
                # No message this cycle; fetch again. The fetch also
                # re-establishes delivery after a broker reconnect (issue #21).
                continue
            except Exception:
                log.warning(
                    "NATS pull fetch failed for %s; will retry",
                    subscription.subject,
                    exc_info=True,
                )
                await fetch_error_sleep(fetch_timeout)
                continue
            await process_durable_batch(msgs, js, subscription, process_message, ack_wait=ack_wait)

    async def _start_one(js, subscription: DurableSubscription) -> None:
        try:
            await ensure_stream_exists(
                js, name=subscription.stream, subjects=[subscription.subject]
            )
        except Exception as exc:
            if _first_time(("stream", subscription.stream, _error_label(exc))):
                log_consumer_stream_check_failure(log, exc, stream=subscription.stream)
        config = ConsumerConfig(max_deliver=max_deliver, ack_wait=ack_wait)
        # Create-or-update the durable BEFORE pull_subscribe binds to it (issue
        # #895): pull_subscribe alone only creates a missing durable and
        # otherwise keeps the server's old config. See ensure_consumer.
        await ensure_consumer(
            js,
            stream=subscription.stream,
            subject=subscription.subject,
            durable=subscription.durable,
            config=config,
        )
        psub = await js.pull_subscribe(
            subscription.subject, durable=subscription.durable, config=config
        )
        task = asyncio.create_task(
            _consume(js, psub, subscription), name=f"NATS consumer {subscription.durable}"
        )
        setattr(app.state, subscription.task_attr, task)

    async def _attempt(
        *, retried: bool
    ) -> tuple[tuple[DurableSubscription | None, BaseException] | None, bool]:
        """One start attempt: (the failure or None, whether it made progress)."""
        nonlocal connection
        progressed = False
        if connection is None:
            try:
                # Only a retried connect is quieted: the inline one logs as the
                # client always did.
                connected = await (
                    connect_nats(url, quiet_first_connect=True) if retried else connect_nats(url)
                )
            except Exception as exc:
                return (None, exc), progressed
            connection = connected
            app.state.nats = connected
            progressed = True
        for subscription in subscriptions:
            if subscription.durable in running:
                continue
            try:
                await _start_one(connection.jetstream(), subscription)
            except Exception as exc:
                return (subscription, exc), progressed
            running.append(subscription.durable)
            progressed = True
        return None, progressed

    def _log_failure(failure: tuple[DurableSubscription | None, BaseException]) -> None:
        subscription, exc = failure
        if subscription is None:
            if _first_time(("connect", None, type(exc).__name__)):
                log_consumer_connect_retry(
                    log,
                    exc,
                    not_running=durables,
                    first_delay=retry_first_seconds,
                    max_delay=retry_max_seconds,
                    reminder=retry_reminder_seconds,
                )
            return
        if _first_time(("setup", subscription.durable, _error_label(exc))):
            log_consumer_setup_retry(
                log,
                exc,
                durable=subscription.durable,
                stream=subscription.stream,
                not_running=[d for d in durables if d not in running],
                running=running,
                first_delay=retry_first_seconds,
                max_delay=retry_max_seconds,
                reminder=retry_reminder_seconds,
            )

    async def _retry(first_failed_at: float) -> None:
        delays = consumer_start_retry_delays(retry_first_seconds, retry_max_seconds)
        last_reminder_at = first_failed_at
        while True:
            await retry_sleep(next(delays))
            failure, progressed = await _attempt(retried=True)
            if failure is None:
                log.info(started_line)
                return
            if progressed:
                delays = consumer_start_retry_delays(retry_first_seconds, retry_max_seconds)
            _log_failure(failure)
            now = clock()
            if now - last_reminder_at >= retry_reminder_seconds:
                log_consumer_start_reminder(
                    log,
                    failure[1],
                    not_running=[d for d in durables if d not in running],
                    elapsed_seconds=now - first_failed_at,
                )
                last_reminder_at = now

    failure, _ = await _attempt(retried=False)
    if failure is None:
        log.info(started_line)
        return True
    first_failed_at = clock()
    _log_failure(failure)
    retry = asyncio.create_task(_retry(first_failed_at), name=CONSUMER_START_RETRY_TASK_NAME)
    log_task_crash(retry, name=CONSUMER_START_RETRY_TASK_NAME, log=log)
    setattr(app.state, CONSUMER_START_RETRY_TASK_ATTR, retry)
    return False


async def stop_durable_consumer(
    app: Any, *, subscriptions: Sequence[DurableSubscription], log: logging.Logger
) -> None:
    """Stop what `run_durable_consumer` started, safe whatever it got to.

    Cancels the start retry first (so it cannot start a loop after the loops
    are stopped), then each durable's loop task, awaiting each through
    `background_tasks.await_stopped_task` (a task that had ended with an error
    is logged by class name and does not stop the rest), then closes
    `app.state.nats`; a close failure is logged and not raised. An attribute
    that is not an `asyncio.Task` is not one the runtime started and is left
    alone.
    """
    retry = getattr(app.state, CONSUMER_START_RETRY_TASK_ATTR, None)
    if isinstance(retry, asyncio.Task):
        retry.cancel()
        await await_stopped_task(retry, name=CONSUMER_START_RETRY_TASK_NAME, log=log)
    for subscription in subscriptions:
        task = getattr(app.state, subscription.task_attr, None)
        if isinstance(task, asyncio.Task):
            task.cancel()
            await await_stopped_task(task, name=f"NATS consumer {subscription.durable}", log=log)

    nc = getattr(app.state, "nats", None)
    if nc:
        try:
            await nc.close()
        except Exception:
            log.warning("Failed to close NATS connection", exc_info=True)


__all__ = [
    "MAX_STREAM_MAX_AGE_SECONDS",
    "MIN_ACK_WAIT_SECONDS",
    "StreamMaxAgeSeconds",
    "NakBackoffSchedule",
    "AckWaitSeconds",
    "heartbeat_interval",
    "validate_ack_wait_seconds",
    "keep_messages_alive",
    "process_batch_with_heartbeat",
    "ensure_stream",
    "ensure_stream_exists",
    "ensure_consumer",
    "nak_delay",
    "parse_nak_backoff_schedule",
    "DEFAULT_NAK_BACKOFF_SECONDS",
    "JS_STREAM_NAME_IN_USE",
    "CONSUMER_START_RETRY_FIRST_SECONDS",
    "CONSUMER_START_RETRY_MAX_SECONDS",
    "CONSUMER_START_RETRY_REMINDER_SECONDS",
    "CONSUMER_START_RETRY_TASK_ATTR",
    "DurableSubscription",
    "consumer_start_retry_delays",
    "log_consumer_connect_retry",
    "log_consumer_setup_retry",
    "log_consumer_start_reminder",
    "PermanentMessageError",
    "process_durable_batch",
    "process_durable_message",
    "publish_to_dlq",
    "run_durable_consumer",
    "stop_durable_consumer",
]
