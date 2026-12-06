import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base
from app.models.user import Role

_schema = settings.db_schema or None
_fk_prefix = f"{settings.db_schema}." if settings.db_schema else ""


def expiry_has_passed(expires_at: datetime, now: datetime) -> bool:
    """True when a token expiring at `expires_at` is expired at the aware instant `now`.

    The ONE expiry comparison for API tokens (issue #1735): the exchange refuses a
    stored token by it (IAM-APITOK-8) and the create schema refuses a requested expiry
    by it (IAM-APITOK-5), so at any one instant the create accepts exactly the
    expiries the exchange would accept. A token is expired from its `expires_at` on
    (`expires_at <= now`); a value with no tzinfo is read as UTC (SQLite drops tzinfo
    on read).
    """
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at <= now


class ApiToken(Base):
    """A long-lived, admin-issued API token for a machine principal.

    The raw token is never stored: only its sha256 hash lives in token_hash. A
    holder exchanges the raw token for a short-lived HERD access JWT; downstream
    services see an ordinary JWT and validate it as usual.
    """

    __tablename__ = "api_tokens"
    __table_args__ = {"schema": _schema} if _schema else {}

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    principal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(f"{_fk_prefix}users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    role: Mapped[Role] = mapped_column(Enum(Role, schema=_schema), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
