"""The body and the answer of the admin settle of one wiring row (WIRE-RETRY-27)."""

import unicodedata
import uuid
from typing import Annotated, Literal

from herd_common.column_text import column_text
from pydantic import BaseModel, Field, field_validator

# The longest reason an admin gives, in characters.
SETTLE_REASON_MAX_LENGTH = 500
# The most VLAN numbers one call confirms.
CHECKED_VLAN_IDS_MAX = 100
# What a reason may not hold: every control character (Cc) and the line and paragraph
# separators (Zl, Zp), so it stays one line wherever it is shown.
REFUSED_REASON_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})
REASON_BLANK_REFUSAL = "reason must say how the switch was checked"
REASON_CONTROL_CHARACTER_REFUSAL = "reason must not contain a control character"


class WiringRowSettleRequest(BaseModel):
    """`reason` is stored on the row and shown to the reservation's owner. `settle_token`
    is the row's own from the wiring status the admin read. `checked_vlan_ids` are the VLAN
    numbers the admin checked on the switches beside the row's own, JSON integers only; they
    are read for an L2 row alone."""

    reason: column_text(SETTLE_REASON_MAX_LENGTH)
    settle_token: Annotated[column_text(64), Field(min_length=64)]
    checked_vlan_ids: list[Annotated[int, Field(strict=True, ge=1, le=4094)]] = Field(
        default_factory=list, max_length=CHECKED_VLAN_IDS_MAX
    )

    @field_validator("reason")
    @classmethod
    def _one_line_that_says_something(cls, reason: str) -> str:
        if any(unicodedata.category(c) in REFUSED_REASON_CATEGORIES for c in reason):
            raise ValueError(REASON_CONTROL_CHARACTER_REFUSAL)
        if not reason.strip():
            raise ValueError(REASON_BLANK_REFUSAL)
        return reason.strip()


class SettledAllocation(BaseModel):
    """One VLAN allocation the call checked. `defined_on` are the switches the ledger still
    lists the VLAN as defined on: once `released`, where the definition may be left. The number
    can have been assigned again since, so before a VLAN is removed by hand from one of them,
    check that no ACTIVE allocation holds the number on that switch."""

    id: uuid.UUID
    vlan_id: int
    released: bool
    defined_on: list[str]


class WiringRowSettleResponse(BaseModel):
    """`outcome` is `already_settled` when this route settled the row before: nothing was
    written and only the allocation check ran again. `allocation_check` is `failed` when the
    row is settled but the check raised (call again), and `not_applicable` on L1 and L3."""

    reservation_id: uuid.UUID
    layer: Literal["l1", "l2", "l3"]
    id: uuid.UUID
    status: str
    outcome: Literal["settled", "already_settled"]
    allocation_check: Literal["done", "failed", "not_applicable"]
    allocations: list[SettledAllocation]
