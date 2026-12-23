import logging
import uuid
from datetime import datetime
from typing import Annotated

from herd_common.column_text import column_text, refuse_nul_deep
from herd_common.device_config import withhold_legacy_refusal_text
from herd_common.json_depth import answer_stored_object, refuse_too_deep
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    field_serializer,
    field_validator,
    model_validator,
)

from app.models.execution_run import ACTION_MAX_LENGTH, PORT_MAX_LENGTH, RunInitiator

logger = logging.getLogger(__name__)


class ExecutionRunResponse(BaseModel):
    id: uuid.UUID
    device_id: uuid.UUID
    driver_id: uuid.UUID
    driver_sha256: str
    action: str
    status: str
    reservation_id: uuid.UUID | None = None
    user_id: uuid.UUID
    # What started the run (CFG-RUN-10): one `RunInitiator` value, `unknown` only on a
    # run written before the record existed whose writer cannot be told from the row.
    initiator: RunInitiator
    # The admin whose retry started the run; null on every run whose initiator is not
    # `retry` (CFG-RUN-5).
    retried_by: uuid.UUID | None = None
    input_params: dict
    # True when the stored input_params nests deeper than JSON_OBJECT_MAX_DEPTH levels
    # and `input_params` leaves out the top-level keys that make it so (CFG-RUN-9):
    # the answer is then not the whole stored value. False for every other run.
    input_params_withheld: bool = False
    output: str | None = None
    error: str | None = None
    port_a: str | None = None
    port_b: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    duration_ms: int | None = None
    created_at: datetime

    model_config = {"from_attributes": True}

    @field_validator("error")
    @classmethod
    def withhold_legacy_refusal(cls, value: str | None) -> str | None:
        """A configure refusal stored before issue #1457 quoted the refused
        config; every run this service answers (the list, the detail, an
        execute, a retry) shows it with that text withheld. The row keeps it."""
        return withhold_legacy_refusal_text(value)

    @model_validator(mode="after")
    def withhold_too_deep_input_params(self) -> "ExecutionRunResponse":
        """A run stored before its arguments were masked (CFG-EXEC-8) can hold an
        `input_params` nested past what a response serializes (255 levels), and every
        answer of it was a 500. Every run this service answers reads `input_params`
        through `answer_stored_object` (CFG-RUN-9): one nested deeper than
        JSON_OBJECT_MAX_DEPTH levels is answered without the top-level keys that make
        it so, `input_params_withheld` true, and one warning naming the run. It runs
        once per answer, when the model is built from the row: by FastAPI from the row
        a route returns, or by `PaginatedExecutionRunResponse` from the rows of a page,
        whose instance FastAPI then validates without running this again. Validating a
        dump of an answer, or the answer itself, once more sees the answered value, so
        it keeps a flag already true and logs nothing. The row keeps what it stores."""
        answered, withheld = answer_stored_object(
            self.input_params,
            logger=logger,
            row=f"Run {self.id} has a stored input_params",
            extra={"action": "run_input_params_withheld", "run_id": str(self.id)},
        )
        if withheld:
            self.input_params = answered
            self.input_params_withheld = True
        return self

    @field_serializer("id", "device_id", "driver_id", "user_id")
    def serialize_uuid(self, value: uuid.UUID) -> str:
        return str(value)

    @field_serializer("reservation_id", "retried_by")
    def serialize_optional_uuid(self, value: uuid.UUID | None) -> str | None:
        return str(value) if value else None


class PaginatedExecutionRunResponse(BaseModel):
    items: list[ExecutionRunResponse]
    total: int
    skip: int
    limit: int


class DeviceCheckRequest(BaseModel):
    device_id: uuid.UUID
    user_id: uuid.UUID


class DeviceCheckResponse(BaseModel):
    run_id: uuid.UUID
    device_id: uuid.UUID
    status: str
    output: str | None = None
    error: str | None = None

    @field_serializer("run_id", "device_id")
    def serialize_uuid(self, value: uuid.UUID) -> str:
        return str(value)


class RunOutcomeResponse(BaseModel):
    """How a run ended, for the service that sent it (CFG-RUN-12)."""

    id: uuid.UUID
    status: str
    error: str | None = None
    started_at: datetime | None = None

    model_config = {"from_attributes": True}


class ManualExecuteRequest(BaseModel):
    device_id: uuid.UUID
    # Written to execution_runs.action and port_a, port_b before the run starts: each
    # is bounded by its column, which PostgreSQL holds to (CFG-EXEC-16, #1803).
    action: column_text(ACTION_MAX_LENGTH)
    user_id: uuid.UUID
    reservation_id: uuid.UUID | None = None
    port_a: column_text(PORT_MAX_LENGTH) | None = None
    port_b: column_text(PORT_MAX_LENGTH) | None = None
    # The driver's keyword arguments, stored as `json` but turned by the driver into
    # command lines its transcript writes to a text column: a NUL character in any
    # string or key is refused before any run (CFG-EXEC-14). The sandbox hands them
    # to the driver whole through a JSON file, so they nest at most
    # JSON_OBJECT_MAX_DEPTH levels deep, the bound inventory holds the `config` it
    # forwards here to (CFG-EXEC-18, INV-COL-7).
    method_kwargs: (
        Annotated[dict, AfterValidator(refuse_nul_deep), AfterValidator(refuse_too_deep)] | None
    ) = None
    dry_run: bool = False
    # The config version `method_kwargs` came from, when there is one (inventory's
    # apply paths send it). The run stores its arguments masked, so a retry reads
    # the configuration back from this version (retry_run, CFG-RUN-7).
    config_version_id: uuid.UUID | None = None


class InternalExecuteRequest(ManualExecuteRequest):
    # The id the run is written under, chosen by the caller, so that a caller whose
    # answer was lost can ask how the run ended (CFG-RUN-12). A new one when absent.
    run_id: uuid.UUID | None = None
    # Past this moment the caller may no longer hold what it sends for (inventory's
    # claim of an apply job), so the run is not started (CFG-EXEC-23).
    start_by: AwareDatetime | None = None
