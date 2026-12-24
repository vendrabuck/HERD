from typing import Annotated

from herd_common.auth_settings import AuthSecretKey, JwtAlgorithm
from herd_common.base_settings import HerdBaseSettings
from herd_common.jetstream import StreamMaxAgeSeconds
from herd_common.outbox import OutboxBatchSize, OutboxRelayTickSeconds, OutboxRetentionSeconds
from pydantic import Field


class Settings(HerdBaseSettings):
    database_url: str  # db login, password, and url go here via DATABASE_URL env var
    db_schema: str = "inventory"
    secret_key: AuthSecretKey
    algorithm: JwtAlgorithm = "HS256"
    cors_origins: str = ""
    internal_api_token: str = ""
    auth_service_url: str = "http://auth:8000"
    execution_service_url: str = "http://execution:8000"
    reservations_service_url: str = "http://reservations:8000"
    cabling_service_url: str = "http://cabling:8000"
    acl_service_url: str = "http://acl:8000"
    secrets_service_url: str = "http://secrets:8000"
    apply_scheduler_interval_seconds: int = 30
    apply_scheduler_enabled: bool = True
    # How far into the future a config-apply job may be scheduled (issue
    # #704). Unbounded scheduling let a job sit queued far longer than any
    # reservation window or ACL grant is likely to remain valid, widening
    # the gap the fire-time authority re-check has to cover.
    apply_job_max_horizon_days: int = 30
    # How long a due job is kept and tried again while a service that decides whether it
    # may still fire does not answer (issue #2254), from the first unanswered try. Twice
    # the scheduler's longest wait between ticks at the default interval (300 seconds,
    # after failed ticks), so one such wait never uses it up. 0 keeps no job: the first
    # unanswered try ends it.
    apply_job_check_retry_seconds: Annotated[int, Field(ge=0, le=86400)] = 600
    # Execution's bound on a configure's driver call, read here from the same variable
    # (issue #2296): how long both apply paths wait for the answer, and when a claim is
    # stale, follow it (apply_outcome.execute_timeout, apply_scheduler.stale_running_after).
    execution_timeout_seconds: int = 30
    minio_endpoint: str = ""
    minio_access_key: str = ""
    minio_secret_key: str = ""
    minio_bucket: str = "herd-drivers"
    minio_use_ssl: bool = False
    driver_max_size_bytes: int = 10_485_760
    driver_storage_path: str = "/data/drivers"
    # Inventory's outbox producer (issue #1945): a committed config version stages its
    # `device.activity` event in the outbox, and the relay publishes it to the
    # HERD_INVENTORY stream, which inventory owns. The broker URL, the stream's
    # retention cap, and the relay's four knobs are the variables reservations and
    # execution read; the retention cap and the relay's three numbers carry the shared
    # types, so one value is refused by all three services or by none (issue #1762,
    # tests/unit/test_outbox_settings_wiring.py).
    nats_url: str = "nats://nats:4222"
    nats_stream_max_age_seconds: StreamMaxAgeSeconds = 7 * 24 * 3600
    outbox_relay_tick_seconds: OutboxRelayTickSeconds = 5.0
    outbox_batch_size: OutboxBatchSize = 100
    outbox_retention_seconds: OutboxRetentionSeconds = 7 * 24 * 3600
    outbox_wake_on_write: bool = True

    log_level: str = "INFO"


settings = Settings()
