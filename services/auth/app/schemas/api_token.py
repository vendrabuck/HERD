import uuid
from datetime import datetime, timezone

from herd_common.column_text import ColumnText
from herd_common.timeutil import to_utc_instant
from pydantic import BaseModel, Field, field_validator
from pydantic_core import PydanticCustomError

from app.models.api_token import expiry_has_passed
from app.models.user import Role

# The instants a datetime can name once converted to UTC, as reservations words the
# same refusal (RES-CREATE-20); an offset near either end names one outside it.
UTC_RANGE_TEXT = "0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z"
EXPIRES_AT_OUT_OF_RANGE = f"expires_at must fall between {UTC_RANGE_TEXT} once converted to UTC"
EXPIRES_AT_NOT_FUTURE = "expires_at must be in the future"


def _utcnow() -> datetime:
    """The create schema's clock, a seam tests replace to judge an expiry at a fixed instant."""
    return datetime.now(timezone.utc)


class CreateApiTokenRequest(BaseModel):
    name: ColumnText = Field(min_length=1, max_length=100)
    principal_id: uuid.UUID
    role: Role
    expires_at: datetime | None = None

    @field_validator("expires_at")
    @classmethod
    def expires_in_the_future(cls, v: datetime | None) -> datetime | None:
        """Take `expires_at` as the UTC instant it names and refuse one already past.

        A value with an offset is converted and one without is taken as UTC (never the
        process's zone); the instant is what the route stores and answers. A value with no
        UTC equivalent is a field error, never a 500. A value the exchange would refuse
        at this instant (`expiry_has_passed`, IAM-APITOK-8) is refused here, judged by
        this service's clock with no grace either way (IAM-APITOK-5, issue #1735).
        Absent or null means no expiry.
        """
        if v is None:
            return None
        try:
            instant = to_utc_instant(v)
        except OverflowError:
            raise PydanticCustomError("value_error", EXPIRES_AT_OUT_OF_RANGE) from None
        if expiry_has_passed(instant, _utcnow()):
            raise PydanticCustomError("value_error", EXPIRES_AT_NOT_FUTURE)
        return instant


class ApiTokenCreatedResponse(BaseModel):
    id: uuid.UUID
    name: str
    principal_id: uuid.UUID
    role: Role
    expires_at: datetime | None = None
    # The raw token is returned ONLY here, at creation time, and is never shown
    # again. Store it securely; it cannot be recovered later.
    token: str


class ApiTokenResponse(BaseModel):
    id: uuid.UUID
    name: str
    principal_id: uuid.UUID
    role: Role
    is_active: bool
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class ExchangeTokenRequest(BaseModel):
    token: str = Field(min_length=1)


class ExchangeTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
