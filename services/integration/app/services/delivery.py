"""Per-subscription webhook delivery and the delivery ledger (issue #33).

A delivery is idempotent on (subscription_id, event_id): a redelivered event that
already has a `delivered` ledger row is skipped, so an at-least-once event stream
never double-sends to an already-delivered subscription. A delivery that
exhausts its retries writes a `dead` ledger row, which is the dead-letter record
the acceptance criteria require. Each delivery runs in its own DB session so the
fan-out can run concurrently (a SQLAlchemy async session is not concurrency-safe).

Before any POST the destination rule is checked again (app/services/destination.py):
a host that no longer resolves to allowed addresses gets a `failed` row with the
fixed text `destination not allowed` and is not retried. Redirects are not
followed: a 3xx answer is a failed attempt like any other non-2xx. The ledger's
`last_error` carries only `upstream answered HTTP <status>` or
`delivery failed (<ClassName>)`; the full error text goes to the log message.

After the destination check and before any POST the subscription's signing key is
read from the secrets service (app/services/signing_keys.py, issue #1106); nothing
is ever signed with an empty or placeholder key. A key that is gone or holds no
usable value gets a `failed` row with the fixed text `signing key not found` and is
not retried. A key that cannot be read now (the secrets service unreachable, slow,
or failing) gets a `failed` row with the fixed text `signing key unavailable`, and
`deliver_one` returns KEY_UNAVAILABLE, on which `handle_event` fails the message so
JetStream redelivers it after the NAK delay; a redelivery skips every subscription
already `delivered` (INTEG-HOOK-17).
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx
from herd_common.retry import retry_with_backoff
from herd_common.webhooks import WEBHOOK_SIGNATURE_HEADER, sign_body
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.models.webhook import WebhookDelivery, WebhookSubscription
from app.services.destination import DESTINATION_NOT_ALLOWED, destination_allowed, target_host
from app.services.signing_keys import SigningKeyMissing, SigningKeyUnavailable, fetch_signing_key

logger = logging.getLogger(__name__)

# Backoff between retry attempts. Kept short so a dead-letter resolves promptly;
# the per-attempt cap is the caller-supplied timeout.
RETRY_INITIAL_DELAY = 0.5
RETRY_MAX_DELAY = 5.0

# Ledger text when the signing key cannot be used (issue #1106).
SIGNING_KEY_NOT_FOUND = "signing key not found"
SIGNING_KEY_UNAVAILABLE = "signing key unavailable"
# deliver_one's outcome when the key could not be read now: the event is retried.
KEY_UNAVAILABLE = "key_unavailable"


@dataclass(frozen=True)
class Target:
    """The immutable subset of a subscription a delivery needs, detached from any
    session so the fan-out can open its own session per delivery."""

    id: object
    target_url: str
    # The secrets-service id of the subscription's signing key, never the key.
    signing_key_id: object


async def load_matching_targets(session_factory, event_name: str) -> list[Target]:
    """Return active subscriptions subscribed to `event_name`, leaving out every
    subscription whose delete began and has not finished (`delete_started_at`
    set, issue #1771), since its signing key may already be gone.

    Matching is done in Python (load active rows, filter by JSON membership) so it
    stays portable across the SQLite unit backend and Postgres; the active set is
    small in practice.
    """
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(WebhookSubscription).where(
                        WebhookSubscription.is_active.is_(True),
                        WebhookSubscription.delete_started_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
    return [
        Target(id=r.id, target_url=r.target_url, signing_key_id=r.signing_key_id)
        for r in rows
        if event_name in (r.event_types or [])
    ]


async def deliver_one(
    session_factory,
    target: Target,
    body: bytes,
    event_id: str,
    event_type: str,
    *,
    timeout: float,
    attempts: int,
) -> str:
    """Deliver one event to one subscription, recording the outcome.

    Returns "skipped" (already delivered), "delivered", "dead", "failed" (the
    destination is not allowed, or the signing key is gone), or KEY_UNAVAILABLE
    (the signing key could not be read now; nothing was sent). Each POST is
    bounded by `timeout`, so a slow receiver cannot stall the other concurrent
    deliveries or the consumer loop. Transient failures (timeouts, connection
    errors, non-2xx) are retried up to `attempts`; on exhaustion a `dead` ledger
    row is written.
    """
    async with session_factory() as session:
        existing = (
            await session.execute(
                select(WebhookDelivery).where(
                    WebhookDelivery.subscription_id == target.id,
                    WebhookDelivery.event_id == event_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None and existing.status == "delivered":
            return "skipped"

        if not await destination_allowed(target.target_url, settings.webhook_allowed_hosts):
            logger.warning(
                "Webhook delivery to subscription %s refused: host %r does not resolve to "
                "an allowed address",
                target.id,
                target_host(target.target_url),
                extra={"action": "webhook_destination_refused"},
            )
            return await _record(
                session,
                existing,
                target,
                event_id,
                event_type,
                status="failed",
                attempts=0,
                response_status=None,
                last_error=DESTINATION_NOT_ALLOWED,
            )

        try:
            signing_value = await fetch_signing_key(target.signing_key_id, target.id)
        except SigningKeyMissing as exc:
            logger.warning(
                "Webhook delivery to subscription %s not sent: its signing key is gone (%s)",
                target.id,
                exc.reason,
                extra={"action": "webhook_signing_key_missing"},
            )
            return await _record(
                session,
                existing,
                target,
                event_id,
                event_type,
                status="failed",
                attempts=0,
                response_status=None,
                last_error=SIGNING_KEY_NOT_FOUND,
            )
        except SigningKeyUnavailable as exc:
            logger.warning(
                "Webhook delivery to subscription %s not sent: its signing key could not "
                "be read (%s); the event will be retried",
                target.id,
                exc.reason,
                extra={"action": "webhook_signing_key_unavailable"},
            )
            await _record(
                session,
                existing,
                target,
                event_id,
                event_type,
                status="failed",
                attempts=0,
                response_status=None,
                last_error=SIGNING_KEY_UNAVAILABLE,
            )
            return KEY_UNAVAILABLE

        signature = sign_body(body, signing_value)
        headers = {
            "Content-Type": "application/json",
            WEBHOOK_SIGNATURE_HEADER: signature,
        }
        state = {"attempts": 0, "status": None}

        async def _post() -> httpx.Response:
            state["attempts"] += 1
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                resp = await client.post(target.target_url, content=body, headers=headers)
            state["status"] = resp.status_code
            resp.raise_for_status()
            return resp

        try:
            await retry_with_backoff(
                _post,
                attempts=attempts,
                initial_delay=RETRY_INITIAL_DELAY,
                max_delay=RETRY_MAX_DELAY,
            )
        except Exception as exc:
            logger.warning(
                "Webhook delivery to subscription %s dead after %d attempts: %s",
                target.id,
                state["attempts"],
                exc,
                extra={"action": "webhook_delivery_dead"},
            )
            return await _record(
                session,
                existing,
                target,
                event_id,
                event_type,
                status="dead",
                attempts=state["attempts"],
                response_status=state["status"],
                last_error=delivery_error_text(exc),
            )

        return await _record(
            session,
            existing,
            target,
            event_id,
            event_type,
            status="delivered",
            attempts=state["attempts"],
            response_status=state["status"],
            last_error=None,
            delivered_at=datetime.now(timezone.utc),
        )


def delivery_error_text(exc: BaseException) -> str:
    """The ledger text for a failed delivery: the answer's status when the
    receiver answered, else the exception's class name. Never the exception's
    own text, which can carry the URL and transport detail."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"upstream answered HTTP {exc.response.status_code}"
    return f"delivery failed ({type(exc).__name__})"


async def _record(
    session,
    existing,
    target: Target,
    event_id: str,
    event_type: str,
    *,
    status: str,
    attempts: int,
    response_status,
    last_error,
    delivered_at: datetime | None = None,
) -> str:
    """Insert or update the ledger row for (subscription, event) and commit."""
    row = existing
    if row is None:
        row = WebhookDelivery(subscription_id=target.id, event_id=event_id, event_type=event_type)
        session.add(row)
    row.status = status
    row.attempts = attempts
    row.response_status = response_status
    row.last_error = last_error
    row.delivered_at = delivered_at
    try:
        await session.commit()
    except IntegrityError:
        # A concurrent delivery of the same (subscription, event) already wrote
        # the row. Treat it as handled rather than double-recording.
        await session.rollback()
        logger.info(
            "Webhook delivery row race for subscription %s event %s; already recorded",
            target.id,
            event_id,
        )
    return status
