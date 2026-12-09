from herd_common.auth_settings import AuthSecretKey, JwtAlgorithm
from herd_common.base_settings import HerdBaseSettings
from herd_common.internal_client import UpstreamTimeoutSeconds
from herd_common.jetstream import parse_nak_backoff_schedule, validate_ack_wait_seconds
from pydantic import field_validator


class Settings(HerdBaseSettings):
    database_url: str
    db_schema: str = "notifications"
    secret_key: AuthSecretKey
    algorithm: JwtAlgorithm = "HS256"
    cors_origins: str = ""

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

    user_profile_service_url: str = "http://user-profile:8000"
    # Seconds each user-profile call that forwards the caller's JWT may take, per
    # phase (issue #1346); the internal preferences read keeps its own 5.
    user_profile_timeout_seconds: UpstreamTimeoutSeconds = 10.0
    auth_service_url: str = "http://auth:8000"
    reservations_service_url: str = "http://reservations:8000"
    internal_api_token: str = ""

    preferences_cache_ttl_seconds: int = 30
    # ROADMAP #13 iter 2: TTL for the cached list of admin user-ids used
    # as fan-out recipients for device health transitions. Admin list is
    # small and slow-changing so a longer TTL is fine.
    health_notify_admin_cache_ttl_seconds: int = 60

    # --- Outbound dispatch channels (ROADMAP #40) ---
    # Instance-level transport config for the email, chat, and webhook
    # dispatchers. Per-user opt-in lives in extras.notifications; these are
    # the shared credentials/endpoints. A channel is "configured" only when
    # its required transport settings are present; an unconfigured channel is
    # skipped (logged once) rather than erroring, so a user can opt in before
    # the operator wires up transport without breaking dispatch.

    # Email (SMTP). email_from + smtp_host are the minimum to be configured.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    smtp_timeout_seconds: float = 10.0
    email_from: str = ""

    # Chat (Slack-style incoming webhook). A single instance-level URL; the
    # message is posted as JSON. Configured when the URL is set.
    chat_webhook_url: str = ""
    chat_timeout_seconds: float = 10.0

    # Outbound webhook. POSTs the notification as JSON, HMAC-signed with
    # webhook_signing_secret (X-HERD-Signature: sha256=<hex>). Configured
    # when both URL and secret are set.
    outbound_webhook_url: str = ""
    webhook_signing_secret: str = ""
    webhook_timeout_seconds: float = 10.0

    log_level: str = "INFO"


settings = Settings()
