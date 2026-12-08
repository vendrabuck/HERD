import uuid
from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field

VALID_RESOURCE_TYPES = {"device", "topology", "reservation", "secret"}
VALID_PERMISSIONS = {"view", "manage"}


def one_of_resource_types(value: str) -> str:
    """THE check of a resource type (IAM-ACL-1). The body field of the grant create
    and of the three check bodies takes it through `ResourceType`; the query
    parameter of `GET /resources` (IAM-ACL-11) and the filter of `GET /grants`
    (IAM-ACL-6) take it as `AfterValidator(one_of_resource_types)` after
    `ColumnText`, so a NUL character is refused as IAM-ACL-15 says first."""
    if value not in VALID_RESOURCE_TYPES:
        opts = ", ".join(sorted(VALID_RESOURCE_TYPES))
        raise ValueError(f"resource_type must be one of: {opts}")
    return value


def one_of_permissions(value: str) -> str:
    """THE check of a permission (IAM-ACL-1). The body field of the grant create and
    of the three check bodies takes it through `Permission`; the query parameter of
    `GET /resources` (IAM-ACL-11) takes it as `AfterValidator(one_of_permissions)`
    after `ColumnText`, so a NUL character is refused as IAM-ACL-15 says first."""
    if value not in VALID_PERMISSIONS:
        raise ValueError(f"permission must be one of: {', '.join(sorted(VALID_PERMISSIONS))}")
    return value


# A resource type or a permission a request body names. A query parameter writes
# `Annotated[ColumnText, AfterValidator(one_of_...)]` instead, so its NUL refusal
# (IAM-ACL-15) answers first.
ResourceType = Annotated[str, AfterValidator(one_of_resource_types)]
Permission = Annotated[str, AfterValidator(one_of_permissions)]


class GrantCreateRequest(BaseModel):
    group_id: uuid.UUID
    resource_type: ResourceType
    resource_id: uuid.UUID
    permission: Permission


class GrantResponse(BaseModel):
    id: uuid.UUID
    group_id: uuid.UUID
    resource_type: str
    resource_id: uuid.UUID
    permission: str
    granted_by: uuid.UUID | None
    granted_at: datetime

    model_config = {"from_attributes": True}


class CheckRequest(BaseModel):
    user_id: uuid.UUID
    resource_type: ResourceType
    resource_id: uuid.UUID
    permission: Permission


class CheckResponse(BaseModel):
    allowed: bool
    grants: list[GrantResponse] = []


class BatchCheckRequest(BaseModel):
    user_id: uuid.UUID
    resource_type: ResourceType
    resource_ids: list[uuid.UUID] = Field(max_length=500)
    permission: Permission


class BatchCheckResponse(BaseModel):
    results: dict[str, bool]


class ResourceRef(BaseModel):
    resource_type: str
    resource_id: uuid.UUID


class PaginatedGrantResponse(BaseModel):
    items: list[GrantResponse]
    total: int
    skip: int
    limit: int
