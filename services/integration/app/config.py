from herd_common.auth_settings import AuthSecretKey, JwtAlgorithm
from herd_common.base_settings import HerdBaseSettings
from herd_common.internal_client import UpstreamTimeoutSeconds
from herd_common.jetstream import parse_nak_backoff_schedule, validate_ack_wait_seconds
from pydantic import field_validator

from app.services.destination import parse_allowed_hosts


class Settings(HerdBaseSettings):
    database_url: str  # db login, password, and url go here via DATABASE_URL env var
    db_schema: str = "integration"
    secret_key: AuthSecretKey
    algorithm: JwtAlgorithm = "HS256"
    cors_origins: str = ""
    reservations_service_url: str = "http://reservations:8000"
    # Seconds each /api/v1 facade forward to reservations may take, per phase
    # (issue #1346).
    reservations_timeout_seconds: UpstreamTimeoutSeconds = 10.0
    # Webhook signing keys live in the secrets service (issue #1106, ADR 0003):
    # create, read, and delete all use the internal routes with INTERNAL_API_TOKEN,
    # and the keys are secrets this service manages (issue #1650).
    secrets_service_url: str = "http://secrets:8000"
    # Seconds each signing key call to the secrets service may take, per phase
    # (issue #1346).
    secrets_timeout_seconds: UpstreamTimeoutSeconds = 10.0
    internal_api_token: str = ""

    # Outbound webhook delivery (issue #33, phase 4).
    nats_url: str = "nats://nats:4222"
    # NAK-delay schedule for both durable consumers' (reservations and health)
    # transient-error branch (issue #895). See execution/app/config.py's field
    # for the full rationale (shared NATS_NAK_BACKOFF_SECONDS env name across
    # all three NATS-consuming services; the validator normalizes and
    # re-validates via herd_common.jetstream.parse_nak_backoff_schedule).
    nats_nak_backoff_seconds: str = "1,5,15,60,120"

    # An after-validator (issue #1872): pydantic refuses a value that is not text
    # (a hand-edited config.json number, list, object, or boolean) first, with a
    # ValidationError located at this field, so the parser sees only a str.
    @field_validator("nats_nak_backoff_seconds")
    @classmethod
    def _validate_nak_backoff_schedule(cls, v: str) -> str:
        return ",".join(str(n) for n in parse_nak_backoff_schedule(v))

    # Durable consumers' ack_wait in seconds (issue #944), shared env name
    # NATS_ACK_WAIT_SECONDS across execution/notifications/integration. The
    # in-progress heartbeat runs at half of it (herd_common.jetstream
    # .heartbeat_interval). Production keeps 30; docker-compose.override.yml
    # pins a short value for integration only, so a live test can outlast it.
    # Refuses to boot below herd_common.jetstream.MIN_ACK_WAIT_SECONDS.
    nats_ack_wait_seconds: int = 30

    @field_validator("nats_ack_wait_seconds")
    @classmethod
    def _validate_ack_wait(cls, v: int) -> int:
        return validate_ack_wait_seconds(v)

    webhook_delivery_timeout_seconds: float = 10.0
    webhook_delivery_attempts: int = 4
    # Test-only in-network 2xx sink for the live webhook delivery test. Off by
    # default and enabled only in docker-compose.override.yml (never in prod),
    # mirroring the HERD_FAULT_INJECTION seam convention.
    webhook_test_sink_enabled: bool = False
    # Internal webhook destinations admitted on purpose (app/services/destination.py):
    # comma-separated hostnames or CIDRs. Empty by default, so every destination
    # must resolve to public addresses; docker-compose.override.yml names the
    # in-network echo sink for the live tests. A malformed CIDR refuses to boot.
    webhook_allowed_hosts: str = ""

    @field_validator("webhook_allowed_hosts")
    @classmethod
    def _validate_allowed_hosts(cls, v: str) -> str:
        parse_allowed_hosts(v)
        return v

    log_level: str = "INFO"


settings = Settings()
