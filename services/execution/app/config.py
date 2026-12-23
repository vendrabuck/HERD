from herd_common.auth_settings import AuthSecretKey, JwtAlgorithm
from herd_common.base_settings import HerdBaseSettings
from herd_common.jetstream import (
    StreamMaxAgeSeconds,
    parse_nak_backoff_schedule,
    validate_ack_wait_seconds,
)
from herd_common.outbox import OutboxBatchSize, OutboxRelayTickSeconds, OutboxRetentionSeconds
from pydantic import field_validator


class Settings(HerdBaseSettings):
    database_url: str
    db_schema: str = "execution"
    secret_key: AuthSecretKey
    algorithm: JwtAlgorithm = "HS256"
    cors_origins: str = ""
    internal_api_token: str = ""

    # Service URLs
    inventory_service_url: str = "http://inventory:8000"
    cabling_service_url: str = "http://cabling:8000"
    acl_service_url: str = "http://acl:8000"
    reservations_service_url: str = "http://reservations:8000"
    secrets_service_url: str = "http://secrets:8000"

    # NATS
    nats_url: str = "nats://nats:4222"
    # JetStream retention cap for HERD_HEALTH and HERD_DLQ (issue #620). 0
    # means no cap. Only takes effect where JetStream state is durable (make
    # prod, the nats-data volume); the dev/test override starts every stream
    # empty on each recreate regardless of this setting. Reservations reads the
    # same variable, so the bound is the shared type's (issue #1762).
    nats_stream_max_age_seconds: StreamMaxAgeSeconds = 7 * 24 * 3600
    # NAK-delay schedule for the reservations consumer's transient-error branch
    # (issue #895): comma-separated seconds passed to msg.nak(delay=...) on
    # each redelivery attempt (delivery 1 gets schedule[0], delivery 2
    # schedule[1], ...), so JetStream actually waits between retries instead
    # of redelivering an unadorned msg.nak() immediately. Shared env name
    # NATS_NAK_BACKOFF_SECONDS across execution/notifications/integration;
    # docker-compose.yml wires the same production default, and
    # docker-compose.override.yml pins a short dev/test schedule. The
    # validator below normalizes and re-validates via
    # herd_common.jetstream.parse_nak_backoff_schedule, which consumer modules
    # call again at import time to get the list[int] nak_delay() uses.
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

    # Execution settings
    driver_cache_path: str = "/data/driver-cache"
    execution_timeout_seconds: int = 30
    status_check_timeout_seconds: int = 10
    # Hypervisor recipe actions (create_instance/destroy_instance) wait on a
    # hypervisor API for minutes, not the 30s driver default (ADR 0004). This is
    # the wall-clock subprocess timeout; RLIMIT_CPU stays at 60s since waiting on
    # a remote API is not CPU time.
    recipe_timeout_seconds: int = 300

    # Recipe-package validation (ADR 0005, issue #28). The validate-package
    # internal endpoint checks unapproved (AI-drafted) packages: size cap on
    # the decoded archive, and a per-method wall-clock timeout for the
    # sandboxed dry-run lifecycle. Dry-run methods simulate and return, so
    # they get the short status-check-style timeout, not recipe_timeout.
    validate_package_max_bytes: int = 10_485_760
    validate_dry_run_timeout_seconds: int = 10

    # Driver-subprocess resource limits (POSIX rlimits applied inside the child
    # wrapper before any driver code is imported; see driver_sandbox._rlimit_pairs).
    # Each limit is applied to the driver child only; 0 leaves that limit
    # unlimited. RLIMIT_AS bounds virtual address space, so library-heavy
    # drivers (numpy/pandas/BLAS) may need it raised or set to 0 per deployment.
    driver_rlimit_as_bytes: int = 256 * 1024 * 1024
    driver_rlimit_cpu_seconds: int = 60
    driver_rlimit_nofile: int = 256
    # RLIMIT_NPROC, off (0) by default (issue #1747). The kernel counts it per
    # real uid across the WHOLE HOST: every process and thread of that uid, in
    # every container that shares the host's user namespace and in every host
    # login with the same numeric uid, not only this child's. Every HERD image
    # runs as uid 1000, so a set value is measured against every HERD stack on
    # the host plus that load, and a driver that starts a thread or a process
    # fails once that count reaches it, whatever the driver itself does. The
    # default bound on a runaway driver is the execution container's process
    # limit instead (compose `pids_limit`, EXECUTION_PIDS_LIMIT), which the
    # kernel counts for this container alone. Set this only for a deployment
    # without that cgroup limit, and then give the service a uid of its own and
    # size the value above everything that uid runs.
    driver_rlimit_nproc: int = 0
    # The execution container's process limit as compose set it: the same
    # EXECUTION_PIDS_LIMIT that docker-compose.yml interpolates into the
    # `execution` service's `pids_limit`, with the same default. Read only by the
    # startup line that says which process bound is in force
    # (process_bound.log_process_bound, CFG-SBX-11); 0 or below means compose set
    # no limit. Changing it here changes no limit.
    execution_pids_limit: int = 1024

    # Whether a driver package's requirements.txt is pip-installed at execution
    # time. Default off: a runtime `pip install` pulls arbitrary code from the
    # network as the service uid, so it is opt-in. When off, drivers must vendor
    # their dependencies into the package's _deps/ directory instead.
    allow_driver_pip_install: bool = False

    # Health-polling scheduler (ROADMAP #13 iter 1)
    health_poll_scheduler_enabled: bool = True
    health_poll_scheduler_tick_seconds: int = 30
    health_poll_registry_refresh_seconds: int = 300
    health_poll_max_consecutive_failures: int = 3
    health_poll_backoff_cap_seconds: int = 3600

    # ROADMAP #13 iter 2: emit a NATS event on bad-news / recovery
    # transitions so notifications can fan out an alert. Toggle off to
    # silence alerts without rolling back the publisher code.
    health_poll_notify_enabled: bool = True

    # Fleet-scale polling (issue #24). batch_size caps how many due rows of
    # registered devices one tick claims; max_concurrency caps how many driver
    # polls (each a driver subprocess) are in flight at once within this replica.
    # Defaults match the pre-#24 behavior exactly: 10 rows per tick, polls fired
    # one at a time.
    health_poll_batch_size: int = 10
    health_poll_max_concurrency: int = 1

    # Event-driven tier intervals (issue #24): a device under an active
    # reservation polls on the in-use cadence, everything else on the idle
    # cadence, driven by the consumed reservation lifecycle events. 0 disables
    # the override so the registry-resolved interval (device or template
    # poll_interval_seconds) applies; both default 0 to preserve the pre-tier
    # cadence exactly.
    health_poll_in_use_interval_seconds: int = 0
    health_poll_idle_interval_seconds: int = 0

    # Fleet-scale template cache (issue #316). Devices sharing a template
    # (the common case) each re-fetched it from inventory on every poll,
    # so a lab with a few templates and many devices multiplied inventory
    # calls by O(polls). The health-poll path now caches a fetched template
    # by template_id for this many seconds; a miss or expiry re-fetches.
    # Matches the registry refresh cadence, since template metadata changes
    # about as rarely as the registry does.
    template_cache_ttl_seconds: int = 300

    # Run-mode split (issue #24): a poller-only replica skips mounting the HTTP
    # API routers at startup (only the bare /health liveness route remains) so
    # the same image can run a horizontally scaled poller fleet next to API
    # replicas (which set health_poll_scheduler_enabled=false).
    execution_poller_only: bool = False

    # Per-connection wiring auto-retry channel (ADR 0007 Decision 6 item 2, issue
    # #345 P3b phase 4). A background sweep reattempts hardware-retryable FAILED
    # l1_connection_assignments rows with the same in-line bounded backoff the apply
    # uses, up to a total-attempts cap; past the cap a row is parked FAILED for manual
    # retry only. Mirrors the health scheduler's run-mode posture: enabled by default
    # so a poller-only replica runs it, and set false on API replicas to keep the
    # background work on the poller fleet. batch_size bounds how many FAILED rows one
    # tick reattempts; interval is the seconds between ticks; max_attempts is the
    # cumulative driver-attempt cap a row may reach before it is manual-only.
    wiring_retry_enabled: bool = True
    wiring_retry_interval_seconds: int = 60
    wiring_retry_batch_size: int = 20
    wiring_retry_max_attempts: int = 10

    # Transactional outbox relay (issue #21). The relay drains unpublished outbox
    # rows to JetStream every tick and prunes published rows past the retention
    # window. Defaults match herd_common.outbox.run_outbox_relay. Issue #682 adds
    # outbox_wake_on_write: wake the relay on a committed write (Postgres
    # LISTEN/NOTIFY) instead of waiting out the rest of the tick; the tick stays
    # the fallback cadence regardless, and False is the ops escape hatch back to
    # tick-only behavior. Reservations reads the same variables, so each bound is
    # the shared type's (issue #1762).
    outbox_relay_tick_seconds: OutboxRelayTickSeconds = 5.0
    outbox_batch_size: OutboxBatchSize = 100
    outbox_retention_seconds: OutboxRetentionSeconds = 7 * 24 * 3600
    outbox_wake_on_write: bool = True

    log_level: str = "INFO"


settings = Settings()
