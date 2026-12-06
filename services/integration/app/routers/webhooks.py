"""Admin-gated CRUD for outbound webhook subscriptions (issue #33, phase 4).

The app is mounted under /api/v1 (Traefik strips the prefix), so these routes
are app-relative /webhooks. Only admins manage subscriptions; the NATS consumer
(app.services.nats_consumer) is what actually delivers events.
"""

import asyncio
import json
import logging
import secrets
import uuid
from collections import OrderedDict
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from herd_common.auth import make_auth_dependencies
from herd_common.webhooks import WEBHOOK_SIGNATURE_HEADER
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models.webhook import WebhookDelivery, WebhookSubscription
from app.schemas.webhook import (
    WebhookCreate,
    WebhookCreated,
    WebhookDeliveryResponse,
    WebhookResponse,
    WebhookUpdate,
)
from app.services.destination import TARGET_NOT_PUBLIC_DETAIL, destination_allowed, target_host
from app.services.signing_keys import (
    KEY_STORE_UNAVAILABLE_DETAIL,
    SigningKeyInUse,
    SigningKeyStoreError,
    delete_signing_key,
    signing_key_name,
    store_signing_key,
)

logger = logging.getLogger(__name__)

_get_current_user_payload, require_admin = make_auth_dependencies(
    secret_key=settings.secret_key,
    algorithm=settings.algorithm,
)

router = APIRouter(prefix="/webhooks", tags=["v1-webhooks"])

# Issue #1106: a subscription migration 0003 paused has no signing key, so a
# resume would only turn every matching event into a `failed` row.
NO_SIGNING_KEY_DETAIL = "This subscription has no signing key; delete it and register it again"
# Issue #1771: a delete began and did not finish, so the key may be gone; only a
# delete that completes ends that state.
DELETE_PENDING_DETAIL = (
    "A delete of this subscription has not finished, so its signing key may be gone; "
    "delete it again"
)
# The secrets service refuses to delete a secret a hypervisor references
# (OPS-SECRET-13), and a hypervisor is the only holder its check can report, so the
# answer says a hypervisor holds the key and gives the step that releases it (issue
# #1788); the upstream detail, with its hypervisor ids and names, is never relayed.
# Since issue #1650 a hypervisor can no longer be pointed at a signing key, so this
# answers only for a reference made before the key was marked managed, by an
# inventory still running an older release during that upgrade, while an older
# release ran after a downgrade (the secrets downgrade drops the mark and the next
# upgrade sets it again), or by a row changed by hand.
SIGNING_KEY_IN_USE_DETAIL = (
    "The signing key of this subscription is the credential of at least one hypervisor "
    "in inventory; point each such hypervisor at another secret or delete it, then "
    "delete the subscription again"
)


def _principal_id(payload: dict) -> uuid.UUID | None:
    sub = payload.get("sub")
    try:
        return uuid.UUID(str(sub)) if sub else None
    except (ValueError, TypeError):
        return None


@router.post("", response_model=WebhookCreated, status_code=status.HTTP_201_CREATED)
async def create_webhook(
    body: WebhookCreate,
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Register an outbound webhook. Returns the secret once so the registrant
    can verify signatures; it is never echoed again on list or get.

    The target's host must resolve to public addresses only, or be admitted by
    WEBHOOK_ALLOWED_HOSTS (app/services/destination.py); otherwise 422 and
    nothing is stored.

    The signing key is stored in the secrets service first (issue #1106), as a
    secret this service manages, through the internal route with
    INTERNAL_API_TOKEN (issue #1650); the subscription row keeps only its id.
    When the secrets service cannot store it, the answer is 503 and nothing is
    stored. When the row cannot be written after the key was stored (the commit
    raised, or the request was cancelled while it ran),
    _settle_unwritten_registration runs to its end, shielded from cancellation,
    before the error propagates."""
    if not await destination_allowed(body.target_url, settings.webhook_allowed_hosts):
        logger.warning(
            "Webhook registration refused: host %r does not resolve to an allowed address",
            target_host(body.target_url),
            extra={"action": "webhook_destination_refused"},
        )
        raise HTTPException(status_code=422, detail=TARGET_NOT_PUBLIC_DETAIL)
    signing_value = body.secret or secrets.token_urlsafe(32)
    subscription_id = uuid.uuid4()
    try:
        key_id = await store_signing_key(subscription_id, signing_value)
    except SigningKeyStoreError as exc:
        logger.warning(
            "Webhook registration refused: the signing key could not be stored (%s)",
            exc.reason,
            extra={
                "action": "webhook_signing_key_store_failed",
                "webhook_id": str(subscription_id),
            },
        )
        raise HTTPException(status_code=503, detail=KEY_STORE_UNAVAILABLE_DETAIL) from None
    sub = WebhookSubscription(
        id=subscription_id,
        target_url=body.target_url,
        event_types=body.event_types,
        signing_key_id=key_id,
        description=body.description,
        created_by=_principal_id(payload),
    )
    db.add(sub)
    try:
        await db.commit()
    except (Exception, asyncio.CancelledError):
        await _run_to_completion(_settle_unwritten_registration(db, subscription_id, key_id))
        raise
    await db.refresh(sub)
    return WebhookCreated(
        id=sub.id,
        target_url=sub.target_url,
        event_types=sub.event_types,
        is_active=sub.is_active,
        description=sub.description,
        created_by=sub.created_by,
        created_at=sub.created_at,
        secret=signing_value,
    )


async def _run_to_completion(work) -> None:
    """Await `work` to its end whatever cancellations arrive meanwhile, then raise
    CancelledError if any did. A cancelled request would otherwise stop the
    cleanup at its first await and leave the stored key behind with no log line
    (CancelledError is not an Exception)."""
    task = asyncio.ensure_future(work)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


async def _settle_unwritten_registration(
    db: AsyncSession, subscription_id: uuid.UUID, key_id: uuid.UUID
) -> None:
    """The commit of a new subscription raised or was cancelled after its key was
    stored. Its outcome is not known: a connection lost after the server
    committed leaves the row written. The row is read again by id; the key is
    removed only when the read finds no row, and kept (and logged) when the row
    exists or the read fails, since deleting a written row's key would fail every
    delivery to it. One case stays open: a commit the server is still completing
    when the read runs is not yet visible to it, so that row loses its key."""
    try:
        await db.rollback()
    except Exception:
        # The read below tells whether anything was written.
        pass
    try:
        found = await db.execute(
            select(WebhookSubscription.id).where(WebhookSubscription.id == subscription_id)
        )
        written = found.first() is not None
    except Exception as exc:
        logger.error(
            "Webhook registration failed after its signing key was stored, and whether "
            "the subscription was written could not be read (%s); the key is kept. If no "
            "subscription %s exists, remove the key with DELETE /internal/secrets/%s"
            "?managed_by=integration and the internal token (the secret named %s); "
            "docs/TROUBLESHOOTING.md, log action webhook_signing_key_orphaned, has the command",
            type(exc).__name__,
            subscription_id,
            key_id,
            signing_key_name(subscription_id),
            extra={"action": "webhook_signing_key_orphaned", "webhook_id": str(subscription_id)},
        )
        return
    if written:
        logger.warning(
            "Webhook registration answered an error, but subscription %s was written; "
            "its signing key is kept",
            subscription_id,
            extra={"action": "webhook_signing_key_kept", "webhook_id": str(subscription_id)},
        )
        return
    await _remove_orphaned_key(subscription_id, key_id)


async def _remove_orphaned_key(subscription_id: uuid.UUID, key_id: uuid.UUID):
    """Remove a key stored for a subscription whose row was never written."""
    try:
        await delete_signing_key(key_id)
    except SigningKeyStoreError as exc:
        logger.error(
            "Webhook registration failed after its signing key was stored, and the key "
            "could not be removed (%s); remove it with DELETE /internal/secrets/%s"
            "?managed_by=integration and the internal token (the secret named %s); "
            "docs/TROUBLESHOOTING.md, log action webhook_signing_key_orphaned, has the command",
            exc.reason,
            key_id,
            signing_key_name(subscription_id),
            extra={"action": "webhook_signing_key_orphaned", "webhook_id": str(subscription_id)},
        )


@router.get("", response_model=list[WebhookResponse])
async def list_webhooks(
    _payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """List subscriptions. Secret omitted for hygiene."""
    rows = (
        (
            await db.execute(
                select(WebhookSubscription).order_by(WebhookSubscription.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [WebhookResponse.model_validate(r) for r in rows]


@router.get("/{webhook_id}", response_model=WebhookResponse)
async def get_webhook(
    webhook_id: uuid.UUID,
    _payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    sub = await db.get(WebhookSubscription, webhook_id)
    if sub is None:
        raise HTTPException(status_code=404, detail="Webhook not found")
    return WebhookResponse.model_validate(sub)


@router.patch("/{webhook_id}", response_model=WebhookResponse)
async def update_webhook(
    webhook_id: uuid.UUID,
    body: WebhookUpdate,
    payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Pause or resume a subscription. The body is `{"is_active": <boolean>}` and
    nothing else; the delivery history is kept. A paused subscription receives no
    event handled after the change, and nothing is queued for it: resuming does
    not replay the events it missed. A delivery already under way when the
    subscription is paused finishes its attempts and is recorded.

    A resume of a subscription with no signing key (one migration 0003 paused,
    issue #1106), or of one whose delete began and has not finished (issue
    #1771; its key may be gone), is refused with 409 and changes nothing."""
    # Issue #1078. The pause binds at load_matching_targets (active rows only);
    # deliver_one does not re-read is_active, so an in-flight fan-out finishes.
    sub = await db.get(WebhookSubscription, webhook_id)
    if sub is None:
        raise HTTPException(status_code=404, detail="Webhook not found")
    if body.is_active and sub.delete_started_at is not None:
        logger.warning(
            "Webhook subscription %s not resumed: its delete has not finished",
            sub.id,
            extra={"action": "webhook_resume_refused", "webhook_id": str(sub.id)},
        )
        raise HTTPException(status_code=409, detail=DELETE_PENDING_DETAIL)
    if body.is_active and sub.signing_key_id is None:
        logger.warning(
            "Webhook subscription %s not resumed: it has no signing key",
            sub.id,
            extra={"action": "webhook_resume_refused", "webhook_id": str(sub.id)},
        )
        raise HTTPException(status_code=409, detail=NO_SIGNING_KEY_DETAIL)
    sub.is_active = body.is_active
    await db.commit()
    await db.refresh(sub)
    changed_by = _principal_id(payload)
    logger.info(
        "Webhook subscription %s %s",
        sub.id,
        "resumed" if sub.is_active else "paused",
        extra={
            "action": "webhook_active_changed",
            "webhook_id": str(sub.id),
            "is_active": sub.is_active,
            "changed_by": str(changed_by) if changed_by else None,
        },
    )
    return WebhookResponse.model_validate(sub)


@router.delete("/{webhook_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_webhook(
    webhook_id: uuid.UUID,
    _payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Delete a subscription, its delivery ledger, and its signing key.

    Three writes, in this order (issue #1771). First the row's
    `delete_started_at` is set and committed, unless an earlier attempt set it:
    from then on the subscription is left out of every event whose targets are
    loaded after the commit, a resume is refused, and nothing clears the mark. A
    fan-out that loaded it earlier is not interrupted: that delivery finishes, and
    records `signing key not found` if the key is gone when it reads it. Second
    the key is removed from the secrets service (issue #1106), through the
    internal route with INTERNAL_API_TOKEN as the service that manages it (issue
    #1650); a key the secrets service no longer has (its 404 `Secret not found`,
    and no other 404) counts as removed. Third the row is deleted, its ledger
    with it.

    When the secrets service refuses because a hypervisor references the key (its
    409 `secret_in_use`, OPS-SECRET-13), the answer is 409 with fixed wording; when
    it cannot remove it for any other reason (unreachable, timed out, or any answer
    but 204, that 404, or that 409), the answer is 503. The secrets service's own
    delete asks inventory whether a hypervisor references the secret
    (OPS-SECRET-14), so an unreachable inventory refuses this delete with 503 too.

    What can be left behind: on a 409 or a 503, or when the request stops after
    the first write, the row is kept with its mark, and its key may or may not
    still exist (a timed-out or lost answer does not say whether the secrets
    service removed it). The row is never deleted while its key may still exist,
    and no event whose targets are loaded after the mark is delivered to it.
    Deleting it again repairs it: the key's removal is safe to repeat, since a
    key already removed answers `Secret not found`, which counts as removed. When
    the secrets service keeps refusing with 409 `secret_in_use`, a hypervisor in
    inventory uses the key as its credential; the row stays marked until that
    hypervisor is pointed at another secret or deleted (docs/TROUBLESHOOTING.md)."""
    sub = await db.get(WebhookSubscription, webhook_id)
    if sub is None:
        raise HTTPException(status_code=404, detail="Webhook not found")
    key_id = sub.signing_key_id
    if key_id is not None:
        # Write 1 of 3, committed before the key is touched: from here the row
        # is left out of every fan-out that loads its targets after this commit
        # and cannot be resumed, so whatever happens next (an answer lost, a
        # refusal, a stop before write 3) never leaves a subscription that goes
        # on delivering without its key; a fan-out loaded before it finishes
        # (INTEG-HOOK-25). Forward-only: kept from the first attempt and never
        # cleared, so no attempt's outcome can make a row live again while
        # another attempt may have removed its key.
        if sub.delete_started_at is None:
            sub.delete_started_at = datetime.now(timezone.utc)
            await db.commit()
        # Write 2, safe to repeat: a key already removed answers `Secret not
        # found`, which delete_signing_key takes as removed.
        try:
            await delete_signing_key(key_id)
        except SigningKeyInUse:
            logger.warning(
                "Webhook delete refused: the signing key is the credential of a hypervisor",
                extra={"action": "webhook_signing_key_in_use", "webhook_id": str(sub.id)},
            )
            raise HTTPException(status_code=409, detail=SIGNING_KEY_IN_USE_DETAIL) from None
        except SigningKeyStoreError as exc:
            logger.warning(
                "Webhook delete refused: the signing key could not be removed (%s)",
                exc.reason,
                extra={"action": "webhook_signing_key_delete_failed", "webhook_id": str(sub.id)},
            )
            raise HTTPException(status_code=503, detail=KEY_STORE_UNAVAILABLE_DETAIL) from None
    # Write 3: the key is confirmed gone (204, or the secrets service's own
    # not-found), or the row never had one, so the row goes, its ledger with it.
    await db.delete(sub)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# Test-only delivery sink. Registered by main.py ONLY when
# settings.webhook_test_sink_enabled is true (set in docker-compose.override.yml,
# never in prod), so it never exists in production. It mirrors the repo's
# HERD_FAULT_INJECTION seam: a test affordance gated to the dev/test stack. The
# services' /health routes are GET-only (405 on POST), so the live webhook
# delivery test needs an in-network endpoint that returns 2xx to POST.
#
# Issue #1107: neither route is open through the gateway. The POST is sent by
# integration's own delivery worker straight to http://integration:8000, which
# carries only the signing headers, so it cannot take a token; it refuses any
# request that arrived through Traefik instead, judged by the forwarding headers
# the gateway adds to every request it proxies. The hit count is admin-only.
test_sink_router = APIRouter(prefix="/webhooks", tags=["v1-webhooks-test-sink"])

# Headers Traefik adds to every request it forwards: Go's reverse proxy sets
# X-Forwarded-For to the client address, and Traefik sets X-Real-Ip. A direct
# in-network POST (the delivery worker's httpx client) carries neither, and a
# client outside the network cannot strip what the gateway adds.
_GATEWAY_FORWARDING_HEADERS = ("x-forwarded-for", "x-real-ip")
SINK_GATEWAY_REFUSED_DETAIL = "The test sink accepts deliveries from inside the stack network only"


def _arrived_through_gateway(request: Request) -> bool:
    return any(name in request.headers for name in _GATEWAY_FORWARDING_HEADERS)


# Longest the sink will sleep before answering (issue #944), so a stray
# delay_ms can never be used to hang the service.
SINK_MAX_DELAY_MS = 10_000
# Arrivals per payload event_id, bounded so a long-lived dev stack cannot grow
# it without limit. Counts POSTs as they ARRIVE (before any delay), which the
# delivery ledger cannot show: its unique (subscription, event) row hides a
# redelivered fan-out's second POST.
_SINK_HITS_MAX_KEYS = 1000
_sink_hits: "OrderedDict[str, int]" = OrderedDict()
# The distinct signature headers each event_id arrived with, in arrival order, so a
# live test can check a delivery was signed with the key it registered (issue
# #1106). Kept for the same ids as _sink_hits, at most this many per id.
_SINK_SIGNATURES_MAX_PER_EVENT = 16
_sink_signatures: dict[str, list[str]] = {}


def _record_sink_hit(body: bytes, signature: str | None = None) -> None:
    try:
        event_id = json.loads(body).get("event_id")
    except (ValueError, AttributeError):
        return
    if not isinstance(event_id, str):
        return
    _sink_hits[event_id] = _sink_hits.pop(event_id, 0) + 1
    seen = _sink_signatures.setdefault(event_id, [])
    if signature is not None and signature not in seen:
        seen.append(signature)
        del seen[:-_SINK_SIGNATURES_MAX_PER_EVENT]
    while len(_sink_hits) > _SINK_HITS_MAX_KEYS:
        dropped, _ = _sink_hits.popitem(last=False)
        _sink_signatures.pop(dropped, None)


@test_sink_router.post("/echo", include_in_schema=False)
async def echo_receiver(request: Request, delay_ms: int = 0):
    """In-network 200 sink for end-to-end delivery verification (test stack only).

    A request that arrived through the gateway is refused with 403 before its
    body is read or counted (issue #1107). `delay_ms` (query parameter on the
    registered target URL, clamped to 0..SINK_MAX_DELAY_MS) makes the sink answer
    slowly, so a live test can hold a webhook fan-out open past the consumer's
    ack_wait (issue #944).
    """
    if _arrived_through_gateway(request):
        logger.warning(
            "Test sink POST refused: it arrived through the gateway",
            extra={"action": "webhook_sink_gateway_refused"},
        )
        raise HTTPException(status_code=403, detail=SINK_GATEWAY_REFUSED_DETAIL)
    body = await request.body()
    _record_sink_hit(body, request.headers.get(WEBHOOK_SIGNATURE_HEADER))
    delay = max(0, min(delay_ms, SINK_MAX_DELAY_MS))
    if delay:
        await asyncio.sleep(delay / 1000)
    return {"ok": True, "received_bytes": len(body)}


@test_sink_router.get("/echo/hits", include_in_schema=False)
async def echo_hits(event_id: str, _payload: dict = Depends(require_admin)):
    """How many POSTs the sink has received whose JSON body carried `event_id`, and
    the distinct signature headers they carried, in arrival order.

    Admin only (issue #1107), the same gate as every subscription route."""
    return {
        "event_id": event_id,
        "count": _sink_hits.get(event_id, 0),
        "signatures": list(_sink_signatures.get(event_id, [])) if event_id in _sink_hits else [],
    }


@router.get("/{webhook_id}/deliveries", response_model=list[WebhookDeliveryResponse])
async def list_deliveries(
    webhook_id: uuid.UUID,
    limit: int = 100,
    _payload: dict = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Recent delivery ledger rows for a subscription (newest first)."""
    sub = await db.get(WebhookSubscription, webhook_id)
    if sub is None:
        raise HTTPException(status_code=404, detail="Webhook not found")
    limit = max(1, min(limit, 500))
    rows = (
        (
            await db.execute(
                select(WebhookDelivery)
                .where(WebhookDelivery.subscription_id == webhook_id)
                .order_by(WebhookDelivery.created_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [WebhookDeliveryResponse.model_validate(r) for r in rows]
