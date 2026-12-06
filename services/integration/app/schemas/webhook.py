"""Pydantic contracts for webhook subscription CRUD and the delivery ledger."""

import uuid
from datetime import datetime

from herd_common.column_text import ColumnText
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

# The event names a subscription may subscribe to. These mirror the `event`
# field on HERD_RESERVATIONS payloads (subjects
# herd.reservations.{created,updated,cancelled,completed,failed,expiring_soon})
# plus, since issue #831, the `event` field on HERD_HEALTH payloads (subject
# herd.health.status_changed, published by execution's health scheduler).
KNOWN_EVENT_TYPES = {
    "reservation.created",
    "reservation.updated",
    "reservation.cancelled",
    "reservation.completed",
    "reservation.failed",
    "reservation.expiring_soon",
    "device.health_transition",
}


class WebhookCreate(BaseModel):
    target_url: ColumnText = Field(min_length=1, max_length=2048)
    event_types: list[str] = Field(min_length=1)
    secret: str | None = Field(default=None, max_length=512)
    description: ColumnText | None = Field(default=None, max_length=1024)

    @field_validator("target_url")
    @classmethod
    def _validate_url(cls, v: str) -> str:
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("target_url must be an http or https URL")
        return v

    @field_validator("event_types")
    @classmethod
    def _validate_events(cls, v: list[str]) -> list[str]:
        unknown = [e for e in v if e not in KNOWN_EVENT_TYPES]
        if unknown:
            raise ValueError(f"unknown event_types {unknown}; allowed: {sorted(KNOWN_EVENT_TYPES)}")
        # De-duplicate while preserving order.
        return list(dict.fromkeys(v))


class WebhookUpdate(BaseModel):
    """Pause (false) or resume (true) a subscription; no other field may be sent."""

    # Issue #1078: extra="forbid" refuses any other key with 422, and StrictBool
    # refuses "false" or 0 rather than casting them.
    model_config = ConfigDict(extra="forbid")

    is_active: StrictBool


class WebhookResponse(BaseModel):
    """Subscription metadata. Secret omitted for hygiene (see WebhookCreated)."""

    id: uuid.UUID
    target_url: str
    event_types: list[str]
    is_active: bool
    description: str | None = None
    created_by: uuid.UUID | None = None
    created_at: datetime
    # Issue #1771: a delete began and has not finished (its signing key may be
    # gone). Such a subscription is left out of every event whose targets are
    # loaded after the mark and cannot be resumed; deleting it again finishes the
    # delete.
    delete_pending: bool = False

    model_config = {"from_attributes": True}


class WebhookCreated(WebhookResponse):
    """Creation response: includes the secret once so the registrant can verify
    signatures. The secret is never returned again on list or get."""

    secret: str


class WebhookDeliveryResponse(BaseModel):
    id: uuid.UUID
    subscription_id: uuid.UUID
    event_id: str
    event_type: str
    status: str
    attempts: int
    response_status: int | None = None
    last_error: str | None = None
    created_at: datetime
    delivered_at: datetime | None = None

    model_config = {"from_attributes": True}
