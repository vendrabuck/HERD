import uuid
from datetime import datetime
from typing import Annotated, Any

from herd_common.column_text import ColumnText, refuse_nul_deep
from herd_common.json_depth import refuse_too_deep
from pydantic import AfterValidator, BaseModel, field_serializer


class DeviceConfigVersionCreate(BaseModel):
    # Stored as `json`, and sent to the device's driver as its keyword arguments when
    # the version is applied; the driver's transcript writes the command lines it
    # builds from them to a text column, so a NUL character in any string or key is
    # refused when the version is created (INV-COL-6). It is answered back by
    # `DeviceConfigVersionDetail`, so it nests at most JSON_OBJECT_MAX_DEPTH levels
    # deep (INV-COL-7).
    config: Annotated[
        dict[str, Any], AfterValidator(refuse_nul_deep), AfterValidator(refuse_too_deep)
    ]
    description: ColumnText | None = None


class DeviceConfigVersionResponse(BaseModel):
    id: uuid.UUID
    device_id: uuid.UUID
    version_number: int
    connection_type: str
    description: str | None = None
    created_by: uuid.UUID
    author_name: str
    created_at: datetime
    restored_from_id: uuid.UUID | None = None
    last_apply_run_id: uuid.UUID | None = None

    model_config = {"from_attributes": True}

    @field_serializer("id", "device_id", "created_by")
    def _ser_uuid(self, value: uuid.UUID) -> str:
        return str(value)

    @field_serializer("restored_from_id", "last_apply_run_id")
    def _ser_optional_uuid(self, value: uuid.UUID | None) -> str | None:
        return str(value) if value else None


class DeviceConfigVersionDetail(DeviceConfigVersionResponse):
    config: dict[str, Any]


class PaginatedDeviceConfigVersions(BaseModel):
    items: list[DeviceConfigVersionResponse]
    total: int
    skip: int
    limit: int
    # The version the device runs (issue #2070, CFG-VER-17): the device's
    # current_config_version_id, which only a real apply that succeeded moves, or
    # null when no version was ever applied. On every page, whatever skip and limit.
    current_config_version_id: uuid.UUID | None


class DeviceConfigDiff(BaseModel):
    version_a: uuid.UUID
    version_b: uuid.UUID
    diff: str

    @field_serializer("version_a", "version_b")
    def _ser_uuid(self, value: uuid.UUID) -> str:
        return str(value)


class DeviceConfigRestoreRequest(BaseModel):
    description: ColumnText | None = None


class DeviceConfigApplyResponse(BaseModel):
    version_id: uuid.UUID
    run_id: uuid.UUID | None = None
    status: str
    error: str | None = None

    @field_serializer("version_id")
    def _ser_uuid(self, value: uuid.UUID) -> str:
        return str(value)

    @field_serializer("run_id")
    def _ser_run_id(self, value: uuid.UUID | None) -> str | None:
        return str(value) if value else None


class ApplyJobScheduleRequest(BaseModel):
    scheduled_for: datetime
    reservation_id: uuid.UUID | None = None
    dry_run: bool = False


class ApplyJobResponse(BaseModel):
    id: uuid.UUID
    device_id: uuid.UUID
    version_id: uuid.UUID
    scheduled_for: datetime
    reservation_id: uuid.UUID | None = None
    dry_run: bool = False
    status: str
    run_id: uuid.UUID | None = None
    error: str | None = None
    created_by: uuid.UUID
    author_name: str
    created_at: datetime
    fired_at: datetime | None = None

    model_config = {"from_attributes": True}

    @field_serializer("id", "device_id", "version_id", "created_by")
    def _ser_uuid(self, value: uuid.UUID) -> str:
        return str(value)

    @field_serializer("reservation_id", "run_id")
    def _ser_optional(self, value: uuid.UUID | None) -> str | None:
        return str(value) if value else None


class PaginatedApplyJobs(BaseModel):
    items: list[ApplyJobResponse]
    total: int
    skip: int
    limit: int


class ApplyJobsInternalSummary(BaseModel):
    """Config-apply job summary for one device: names and a count only.

    Feeds the AI orchestrator's purpose classifier (issue #646 phase 2, ADR
    0013 point 11), which is explicit that config-apply jobs contribute
    names and counts only, never job contents or configs. `names` is the
    deduplicated, non-null set of the associated config versions' free-text
    `description` (a human label the author wrote), never the version's
    `config` JSON; it is capped so a device with many jobs cannot balloon
    the response.
    """

    count: int
    names: list[str]
