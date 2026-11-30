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

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from herd_common.auth import make_auth_dependencies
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
# The admin's own bearer value, forwarded to the secrets service's admin routes
# when a signing key is stored or removed (issue #1106). require_admin has
# already validated it.
bearer_scheme = HTTPBearer()


def _forwarded_authorization(credentials: HTTPAuthorizationCredentials) -> str:
    return f"Bearer {credentials.credentials}"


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
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Register an outbound webhook. Returns the secret once so the registrant
    can verify signatures; it is never echoed again on list or get.

    The target's host must resolve to public addresses only, or be admitted by
    WEBHOOK_ALLOWED_HOSTS (app/services/destination.py); otherwise 422 and
    nothing is stored.

    The signing key is stored in the secrets service first (issue #1106); the
    subscription row keeps only its id. When the secrets service cannot store
    it, the answer is 503 and nothing is stored. When the row cannot be written
    after the key was stored, the key is removed again before the error
    propagates; a removal that fails is logged with the subscription id, which
    names the leftover secret."""
    if not await destination_allowed(body.target_url, settings.webhook_allowed_hosts):
        logger.warning(
            "Webhook registration refused: host %r does not resolve to an allowed address",
            target_host(body.target_url),
            extra={"action": "webhook_destination_refused"},
        )
        raise HTTPException(status_code=422, detail=TARGET_NOT_PUBLIC_DETAIL)
    signing_value = body.secret or secrets.token_urlsafe(32)
    subscription_id = uuid.uuid4()
    authorization = _forwarded_authorization(credentials)
    try:
        key_id = await store_signing_key(subscription_id, signing_value, authorization)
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
    except Exception:
        await db.rollback()
        await _remove_orphaned_key(subscription_id, key_id, authorization)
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


async def _remove_orphaned_key(subscription_id: uuid.UUID, key_id: uuid.UUID, authorization: str):
    """Remove a key stored for a subscription whose row was never written."""
    try:
        await delete_signing_key(key_id, authorization)
    except SigningKeyStoreError as exc:
        logger.error(
            "Webhook registration failed after its signing key was stored, and the key "
            "could not be removed (%s); delete the secret named %s",
            exc.reason,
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
    subscription is paused finishes its attempts and is recorded."""
    # Issue #1078. The pause binds at load_matching_targets (active rows only);
    # deliver_one does not re-read is_active, so an in-flight fan-out finishes.
    sub = await db.get(WebhookSubscription, webhook_id)
    if sub is None:
        raise HTTPException(status_code=404, detail="Webhook not found")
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
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
):
    """Delete a subscription, its delivery ledger, and its signing key.

    The key is removed from the secrets service first (issue #1106); a key the
    secrets service no longer has counts as removed. When the secrets service
    cannot remove it (unreachable, or any answer but 204 or 404), the answer is
    503 and nothing is deleted, so a subscription is never deleted while its key
    stays behind. The secrets service's own delete asks inventory whether a
    hypervisor references the secret (OPS-SECRET-14), so an unreachable inventory
    refuses this delete with 503 too."""
    sub = await db.get(WebhookSubscription, webhook_id)
    if sub is None:
        raise HTTPException(status_code=404, detail="Webhook not found")
    if sub.signing_key_id is not None:
        try:
            await delete_signing_key(sub.signing_key_id, _forwarded_authorization(credentials))
        except SigningKeyStoreError as exc:
            logger.warning(
                "Webhook delete refused: the signing key could not be removed (%s)",
                exc.reason,
                extra={"action": "webhook_signing_key_delete_failed", "webhook_id": str(sub.id)},
            )
            raise HTTPException(status_code=503, detail=KEY_STORE_UNAVAILABLE_DETAIL) from None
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


def _record_sink_hit(body: bytes) -> None:
    try:
        event_id = json.loads(body).get("event_id")
    except (ValueError, AttributeError):
        return
    if not isinstance(event_id, str):
        return
    _sink_hits[event_id] = _sink_hits.pop(event_id, 0) + 1
    while len(_sink_hits) > _SINK_HITS_MAX_KEYS:
        _sink_hits.popitem(last=False)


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
    _record_sink_hit(body)
    delay = max(0, min(delay_ms, SINK_MAX_DELAY_MS))
    if delay:
        await asyncio.sleep(delay / 1000)
    return {"ok": True, "received_bytes": len(body)}


@test_sink_router.get("/echo/hits", include_in_schema=False)
async def echo_hits(event_id: str, _payload: dict = Depends(require_admin)):
    """How many POSTs the sink has received whose JSON body carried `event_id`.

    Admin only (issue #1107), the same gate as every subscription route."""
    return {"event_id": event_id, "count": _sink_hits.get(event_id, 0)}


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
