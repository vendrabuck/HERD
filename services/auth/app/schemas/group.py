import uuid
from datetime import datetime
from typing import Any

from herd_common.column_text import ColumnText
from herd_common.explicit_null import refuse_explicit_null
from pydantic import BaseModel, Field, ValidationInfo, field_validator

from app.schemas.pagination import Paginated


class GroupCreateRequest(BaseModel):
    name: ColumnText = Field(min_length=1, max_length=100)
    description: ColumnText | None = Field(default=None, max_length=2000)


class GroupUpdateRequest(BaseModel):
    """Body of PUT /groups/{id}: an omitted field is kept and an explicit null
    description clears it (update_group applies exclude_unset). name is a NOT NULL
    column, so a null name is refused by name as a 422 (issue #1654: it used to
    answer 200 and change nothing)."""

    name: ColumnText | None = Field(default=None, min_length=1, max_length=100)
    description: ColumnText | None = Field(default=None, max_length=2000)

    @field_validator("name", mode="before")
    @classmethod
    def _refuse_explicit_null(cls, v: Any, info: ValidationInfo) -> Any:
        return refuse_explicit_null(v, info)


class GroupMemberResponse(BaseModel):
    user_id: uuid.UUID
    username: str
    email: str
    added_at: datetime

    model_config = {"from_attributes": True}


class GroupResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    modified_by: uuid.UUID | None = None

    model_config = {"from_attributes": True}


class GroupDetailResponse(GroupResponse):
    members: list[GroupMemberResponse] = []


class AddMemberRequest(BaseModel):
    user_id: uuid.UUID


class BulkAddMembersRequest(BaseModel):
    user_ids: list[uuid.UUID] = Field(max_length=500)


class BulkRemoveMembersRequest(BaseModel):
    user_ids: list[uuid.UUID] = Field(max_length=500)


class BulkUserGroupsRequest(BaseModel):
    user_ids: list[uuid.UUID] = Field(max_length=500)


class BulkMemberAddResponse(BaseModel):
    added: int = 0
    skipped: int = 0


class BulkMemberRemoveResponse(BaseModel):
    removed: int = 0
    not_found: int = 0


class PaginatedGroupResponse(Paginated[GroupResponse]):
    pass
