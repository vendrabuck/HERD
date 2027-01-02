from typing import Annotated

from herd_common.auth_settings import AuthSecretKey, JwtAlgorithm
from herd_common.base_settings import HerdBaseSettings
from herd_common.internal_client import UpstreamTimeoutSeconds
from herd_common.jetstream import (
    AckWaitSeconds,
    NakBackoffSchedule,
    StreamMaxAgeSeconds,
)
from herd_common.outbox import OutboxBatchSize, OutboxRelayTickSeconds, OutboxRetentionSeconds
from pydantic import Field, field_validator
from pydantic_settings import NoDecode


class Settings(HerdBaseSettings):
    database_url: str  # db login, password, and url go here via DATABASE_URL env var
    db_schema: str = "reservations"
    secret_key: AuthSecretKey
    algorithm: JwtAlgorithm = "HS256"
    cors_origins: str = ""
    inventory_service_url: str = "http://inventory:8000"
    auth_service_url: str = "http://auth:8000"
    execution_service_url: str = "http://execution:8000"
    cabling_service_url: str = "http://cabling:8000"
    ai_orchestrator_service_url: str = "http://ai-orchestrator:8000"
    nats_url: str = "nats://nats:4222"
    # JetStream retention cap for HERD_RESERVATIONS (issue #620). 0 means no
    # cap. Only takes effect where JetStream state is durable (make prod, the
    # nats-data volume); the dev/test override starts every stream empty on
    # each recreate regardless of this setting. Execution reads the same
    # variable, so the bound is the shared type's (issue #1762).
    nats_stream_max_age_seconds: StreamMaxAgeSeconds = 7 * 24 * 3600
    # The activity consumer (issue #1944, the durable `reservations-execution-activity`
    # on HERD_EXECUTION). NAK-delay schedule of its transient-error branch, the shared
    # NATS_NAK_BACKOFF_SECONDS variable execution, notifications, and integration read
    # too (issue #895); normalized and re-validated by
    # herd_common.jetstream.parse_nak_backoff_schedule, refused at startup when
    # malformed.
    nats_nak_backoff_seconds: NakBackoffSchedule = "1,5,15,60,120"

    # The durable's ack_wait in seconds, the shared NATS_ACK_WAIT_SECONDS (issue #944);
    # the in-progress heartbeat runs at half of it (herd_common.jetstream
    # .heartbeat_interval). Below herd_common.jetstream.MIN_ACK_WAIT_SECONDS (2) the
    # service does not start.
    nats_ack_wait_seconds: AckWaitSeconds = 30

    internal_api_token: str = ""
    # Sleep between expiration ticks; at least 1, since asyncio.sleep returns at
    # once for 0 or less and the loop would query the database without pause
    # (issue #1736). Below 1 stops the service at startup.
    expiration_interval_seconds: int = Field(default=60, ge=1)
    # Transactional outbox relay (issue #21). The relay drains unpublished outbox
    # rows to JetStream every tick and prunes published rows past the retention
    # window. Defaults match herd_common.outbox.run_outbox_relay. Execution reads
    # the same variables, so each bound is the shared type's (issue #1762).
    outbox_relay_tick_seconds: OutboxRelayTickSeconds = 5.0
    outbox_batch_size: OutboxBatchSize = 100
    outbox_retention_seconds: OutboxRetentionSeconds = 7 * 24 * 3600
    # Issue #682: wake the relay on a committed write (Postgres LISTEN/NOTIFY)
    # instead of waiting out the rest of the tick. True by default; the tick
    # stays the fallback cadence regardless. False is the ops escape hatch
    # back to tick-only behavior.
    outbox_wake_on_write: bool = True
    # ROADMAP #40: lead window before end_time in which the expiration task
    # emits a reservation.expiring_soon reminder onto HERD_RESERVATIONS. An
    # ACTIVE reservation whose end_time is within this many seconds of now (and
    # still in the future) gets exactly one reminder, deduped via
    # expiry_reminder_sent_at. 0 disables the reminder; a negative value stops
    # the service at startup (issue #1736).
    expiry_reminder_lead_seconds: int = Field(default=3600, ge=0)

    # Dynamic-resource provisioning backstop (ADR 0004, issues #32 and #2584): the longest
    # silence. A PENDING_PROVISION reservation carrying dynamic requests is failed by the
    # expiration task once this service has heard nothing for this many seconds of work on
    # its instances, or on what is ahead of them in execution's queue
    # (services/provision_progress.py), so a lost callback, a dead execution, or a create
    # that hangs never strands a reservation. A physical-only row stranded by a restart is
    # moved back to PENDING by the same number of seconds, counted from its claim. 0
    # disables both backstops; a negative value stops the service at startup (issue #1736).
    provision_timeout_seconds: int = Field(default=900, ge=0)
    # The longest a booking's instances wait behind other work (issue #2584): execution's
    # work on other events keeps a reservation waiting for this many seconds after it
    # entered PENDING_PROVISION, and no longer, so a queue that never drains ends too. Work
    # on the reservation's own instances is not bounded by it. One day: a booking of 50
    # instances whose recipe steps each take the whole default RECIPE_TIMEOUT_SECONDS
    # takes 12.5 hours. At least 1; below it the service does not start.
    provision_queue_limit_seconds: int = Field(default=24 * 3600, ge=1)

    # Reservation create-time window validation.
    # A start_time earlier than now minus this grace is rejected, so a user
    # cannot book a window that already passed. The grace tolerates clock skew
    # and "start now" requests; the expiration task still activates PENDING
    # reservations whose start has ticked past. 0 allows no grace at all; a
    # negative value stops the service at startup (issue #1736), since it would
    # refuse every start earlier than now plus its absolute value.
    reservation_start_grace_seconds: int = Field(default=300, ge=0)
    # Maximum reservation duration (end_time - start_time). 0 disables the cap; a
    # negative value stops the service at startup (issue #1736), since it would
    # refuse every window.
    reservation_max_duration_seconds: int = Field(default=30 * 24 * 3600, ge=0)
    # How far ahead of now a new booking may start (issue #1556), default 365
    # days. A start later than now plus this is rejected on create; exactly the
    # bound passes. 0 disables the bound; a negative or non-integer value stops
    # the service at startup. Any positive value is honored as written, so a
    # bound shorter than the grace above leaves only near-immediate starts.
    reservation_max_start_ahead_seconds: int = Field(default=365 * 24 * 3600, ge=0)

    # Maximum span (range_end - range_start) accepted by GET /calendar (issue
    # #315). The endpoint has no LIMIT and no pagination, so an unbounded,
    # client-controlled window can load and hold an unbounded result set in
    # memory; a window wider than this is rejected with 422 rather than
    # silently loading everything. 0 disables the cap; a negative value stops
    # the service at startup (issue #1736).
    calendar_max_span_days: int = Field(default=366, ge=0)

    # Maximum span (window_end - window_start) accepted by GET
    # /reports/utilization and /reports/utilization.csv (issue #389, the
    # deferred sibling of #315). The builder has no LIMIT and no pagination,
    # so an unbounded, client-controlled window can load and hold an
    # unbounded result set in memory; a window wider than this is rejected
    # with 422 rather than silently loading everything. 0 disables the cap; a
    # negative value stops the service at startup (issue #1736).
    utilization_max_span_days: int = Field(default=366, ge=0)

    # Background purpose-classification sweep (issue #646 phase 2, ADR 0013
    # point 8's end-of-reservation pass). Since issue #702 it runs on its own
    # asyncio task (purpose_classify_loop in app/main.py), independent of
    # expiration_interval_seconds above: it is the only reconciler bound by an
    # LLM call rather than a DB or fast HTTP round trip, so a slow or hung
    # orchestrator must not delay the other sweep reconcilers behind it. Each
    # tick of that loop picks up to this many eligible rows (
    # purpose_classify_requested_at set, no purpose_suggestion yet, under the
    # attempt cap) per tick, oldest requested first, and calls the AI
    # orchestrator's internal classify-purpose endpoint for each. Both are at
    # least 1 (issue #1736): an interval below 1 makes the loop run without
    # pause, and a batch below 1 selects no row (on Postgres a negative LIMIT
    # fails every tick). Below 1 stops the service at startup.
    purpose_classify_interval_seconds: int = Field(default=60, ge=1)
    purpose_classify_batch_size: int = Field(default=20, ge=1)
    # Per-row cap on sweep attempts. Every outcome that belongs to the row counts one
    # (PURPOSE_CLASSIFY_ROW_OUTCOMES in app/services/purpose_service.py): no answer in time, an
    # answer the model gave that cannot be used, and any other failure. The owner's
    # spent daily quota counts none, and the tick goes on with other owners' rows. A
    # request the provider refused counts when it answered for another row of the tick. What
    # says nothing about the row (the provider's own error or rate limit, an outage, the
    # feature off, a refused internal token) ends the tick and counts none; it can
    # be one row's own at every tick, so that row then goes behind the others. A row
    # at the cap is skipped until an admin backfill or a taxonomy/config
    # change makes it worth retrying by hand; there is no automatic reset. At
    # least 1 (issue #1736): a cap below 1 lets no row be tried, so no requested
    # classification is ever made. Below 1 stops the service at startup.
    purpose_classify_max_attempts: int = Field(default=3, ge=1)
    # Per-call timeout for the orchestrator's classify-purpose call. An answer
    # that takes longer raises httpx.ReadTimeout, which counts an attempt against
    # the row being classified (see purpose_classify_max_attempts above) and lets
    # the reconciler move on to the next row instead of stalling the whole
    # queue behind one slow answer. A connection that takes longer asked nothing:
    # it ends the tick and counts none. A finite number of seconds above zero
    # (issue #1736): 0 or less would time every call out at once, so nothing would
    # ever be classified. Anything else stops the service at startup.
    purpose_classify_timeout_seconds: UpstreamTimeoutSeconds = 30.0

    # Lab purpose classification (issue #646 phase 1). The taxonomy is a plain
    # string list validated at write time, not a Postgres enum and not a
    # categories table (decision recorded for ADR 0013): a row keeps whatever
    # value it was written with even if that value is later dropped from this
    # list. PURPOSE_CATEGORIES overrides the whole list as a comma-separated
    # string; NoDecode stops pydantic-settings from trying to JSON-decode the
    # env value before the validator below can split it.
    purpose_categories: Annotated[list[str], NoDecode] = [
        "qa_regression",
        "support_case_replication",
        "feature_development",
        "customer_demo_poc",
        "training",
        "performance_benchmark",
        "other",
    ]

    log_level: str = "INFO"

    @field_validator("purpose_categories", mode="before")
    @classmethod
    def _split_purpose_categories(cls, v: object) -> object:
        if isinstance(v, str):
            return [item.strip() for item in v.split(",") if item.strip()]
        return v


settings = Settings()
