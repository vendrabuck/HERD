"""Outbound webhook subscriptions and the delivery ledger (issue #33, phase 4).

An admin registers a WebhookSubscription (target URL, subscribed event types,
shared HMAC signing key, the key kept in the secrets service). The NATS consumer
fans reservation lifecycle events (HERD_RESERVATIONS) and, since issue #831,
device health transition events (HERD_HEALTH) out to every matching active
subscription and records each attempt in WebhookDelivery, which doubles as the
at-least-once dedup ledger and the dead-letter record on retry exhaustion.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None

# JSONB on Postgres (queryable, compact), plain JSON on the SQLite unit-test
# backend.
_json_type = JSON().with_variant(JSONB(), "postgresql")


class WebhookSubscription(Base):
    __tablename__ = "webhook_subscriptions"
    __table_args__ = (*([{"schema": _schema}] if _schema else [{}]),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    target_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    # List of subject-or-event names, e.g. ["reservation.created","reservation.failed"].
    event_types: Mapped[list] = mapped_column(_json_type, nullable=False, default=list)
    # The id of the secret in the secrets service that holds this subscription's
    # HMAC signing key (issue #1106, ADR 0003). The key itself is never stored in
    # this schema: delivery reads it over the secrets service's internal route
    # (app/services/signing_keys.py). Null only on a row that migration 0003
    # found holding a key in plaintext; that row was paused and never signs.
    signing_key_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    description: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # When a delete of this subscription first began (issue #1771): the delete
    # route commits it before it asks the secrets service to remove the signing
    # key, and nothing ever clears it; only the row's own delete ends it. A row
    # with it set is left out of every fan-out that loads its targets after the
    # mark commits (load_matching_targets) and cannot be resumed, because its key
    # may already be gone; a fan-out loaded earlier finishes, and records
    # `signing key not found` if the key is gone by then. Null on every other row.
    delete_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    @property
    def delete_pending(self) -> bool:
        """A delete began and has not finished: the row awaits a delete that
        completes (WebhookResponse.delete_pending)."""
        return self.delete_started_at is not None


def _fk_target(table: str) -> str:
    """Schema-qualified FK target, so the FK resolves under the integration schema."""
    return f"{_schema}.{table}.id" if _schema else f"{table}.id"


class WebhookDelivery(Base):
    """Per-(subscription, event) delivery ledger and dead-letter record."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        # At-least-once dedup: one row per (subscription, source event), so a
        # redelivered NATS event never double-sends to an already-delivered
        # subscription.
        Index(
            "uq_webhook_delivery_subscription_event",
            "subscription_id",
            "event_id",
            unique=True,
        ),
        *([{"schema": _schema}] if _schema else [{}]),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    subscription_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(_fk_target("webhook_subscriptions"), ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # The stable payload event_id (outbox, issue #21); the delivery idempotency key.
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    # "delivered" | "failed" | "dead".
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
