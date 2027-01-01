import logging
from typing import Literal

from herd_common.auth_settings import AuthSecretKey, JwtAlgorithm
from herd_common.base_settings import HerdBaseSettings
from pydantic import Field, field_validator

logger = logging.getLogger(__name__)


class Settings(HerdBaseSettings):
    secret_key: AuthSecretKey
    algorithm: JwtAlgorithm = "HS256"
    cors_origins: str = ""

    # First-time DB integration for ai-orchestrator (Branch 3: multi-turn chat).
    # Conversations and their messages live in the `ai_orchestrator` schema in
    # the shared Postgres; the rest of the service still operates statelessly.
    database_url: str = "sqlite+aiosqlite:///:memory:"
    db_schema: str = "ai_orchestrator"

    # Multi-turn assistant: bounds applied on every turn before the call.
    # Idle-conversation retention (issue #338): conversations, including the
    # persisted question text in assistant_messages.content_blocks, live
    # until this many hours pass with no activity, then the sweeper
    # (app/tasks/conversation_sweeper.py) deletes them. Must stay positive;
    # 0 or negative does not mean "never retain", it would mean every
    # conversation is eligible for deletion the instant it is created, which
    # is rejected below rather than silently honored.
    assistant_conversation_ttl_hours: int = 24
    assistant_max_turns: int = 40
    assistant_history_token_budget: int = 60000
    assistant_sweeper_interval_seconds: int = 3600

    # AI provider selection. "anthropic" uses the AsyncAnthropic SDK against
    # Anthropic's API; "openai_compat" uses AsyncOpenAI against any compatible
    # chat-completions endpoint (vLLM, Ollama, LM Studio, OpenAI, Azure OpenAI).
    ai_provider: Literal["anthropic", "openai_compat"] = "anthropic"
    # Required when ai_provider="openai_compat"; ignored otherwise.
    ai_base_url: str = ""
    # Canonical AI credential. Required for the hosted Anthropic API; a local
    # keyless Anthropic-compatible endpoint (vLLM) needs only ai_base_url.
    ai_api_key: str = ""
    ai_model: str = "claude-sonnet-4-6"
    ai_max_tokens: int = 4096
    # Bounded auto-repair for topology generation (commit-side fail-fast
    # hardening, diagnosis option 3): how many times to re-prompt the model
    # after a repairable proposal-validation failure (unknown template,
    # over-count, duplicate role, dangling edge role, element_to_element
    # edge, self-loop edge, duplicate device-to-device edge) before giving
    # up. 0 disables repair: the first repairable mistake fails the request
    # immediately instead of spending a second provider call. Replaces the
    # old hardcoded MAX_REPAIR_ATTEMPTS constant in app/services/generator.py.
    ai_generate_max_repairs: int = Field(default=2, ge=0, le=5)
    # Issue #2034 (AI-PROV-22): the bounds on the model requests of the seven
    # structured calls (topology proposal, template identity, recipe draft, device plan,
    # mapping of columns, proposed template, purpose classification). Each request may take
    # at most ai_structured_call_timeout_s,
    # and every request of one route request ends by ai_structured_deadline_s after
    # the first one was sent. The defaults assume a server that writes about 30 output
    # tokens a second (not measured); a slower one needs both raised together
    # (docs/ENV_VARS.md has the arithmetic).
    ai_structured_call_timeout_s: float = Field(default=300.0, gt=0)
    ai_structured_deadline_s: float = Field(default=600.0, gt=0)
    # Per-user daily token budget (input + output) across all AI features:
    # topology generation, the reservation assistant, and template-identity
    # suggestions. 0 (default) disables enforcement entirely and writes no
    # usage rows, so behavior is unchanged until an operator opts in. When
    # positive, a caller whose accumulated tokens for the current UTC day
    # already meet or exceed this value is rejected with HTTP 429 before the
    # provider is called. Counts reset implicitly on the UTC day boundary.
    ai_daily_token_quota: int = 0
    # Verify the TLS cert of ai_base_url. Set false only for an on-prem
    # openai_compat endpoint behind a self-signed cert (e.g. a local vLLM
    # server); ignored for the anthropic provider.
    ai_tls_verify: bool = True
    # Optional CA bundle path (inside the container) to verify ai_base_url
    # against, e.g. a pinned self-signed on-prem cert. Takes precedence over
    # ai_tls_verify: when set, verification stays on and fails closed, which is
    # preferable to ai_tls_verify=false for a known on-prem endpoint.
    ai_ca_cert: str = ""

    # Deprecated legacy env var. Not read as a fallback for ai_api_key anywhere
    # in the code (issue #339); kept as a field only so
    # warn_if_anthropic_api_key_unused() below can detect an operator who set
    # it expecting the old, never-implemented fallback and warn loudly instead
    # of AI features silently staying disabled.
    anthropic_api_key: str = ""

    upload_max_file_bytes: int = 5 * 1024 * 1024
    upload_max_files: int = 5
    upload_max_extracted_chars: int = 80_000

    # Reservation assistant (iter 2: agentic read-only)
    assistant_max_tool_iterations: int = 8
    assistant_tool_result_char_cap: int = 8000
    assistant_overall_deadline_s: float = 90.0
    assistant_per_call_timeout_s: float = 20.0

    # Iter 3 write tools: gated off by default so the feature lands dark and
    # can be flipped per environment once a confirmation UI is in place.
    ai_write_tools_enabled: bool = False

    # Documentation lookup tools (ADR 0015, issue #31). Read-only reference
    # material for the reservation assistant. The built-in manual corpus is on
    # by default; operator corpora and web fetching are opt-in. The two tools
    # are advertised only when at least one source is enabled, and the gate is
    # re-checked at the dispatch boundary, not just in the advertised list.
    ai_docs_manual_enabled: bool = True
    # Comma-separated `name=/abs/path` entries, each a directory of .md, .txt,
    # or .html files mounted into the container. A missing or unreadable
    # directory is logged once and skipped, never fatal.
    ai_docs_corpus_dirs: str = ""
    # Web fetching is off by default: with it off, a read_doc naming the "web"
    # source is refused at dispatch even if the model emits the call.
    ai_docs_web_enabled: bool = False
    # Comma-separated https:// URL prefixes the web source may fetch. End each
    # prefix with "/" so it cannot match a longer sibling path. An empty list
    # means nothing is fetchable, so the web source stays effectively off.
    ai_docs_web_allowed_prefixes: str = ""
    # Hard cap on the bytes read from one web response before the body is cut.
    ai_docs_web_max_bytes: int = 524288
    # Corpus indexes are built lazily and rebuilt when older than this, so an
    # operator can update a mounted corpus without restarting the service.
    ai_docs_index_ttl_seconds: int = 600

    # AI-assisted recipe authoring (ADR 0005, issue #28). Default off: the
    # feature asks an LLM to draft code that will run against lab
    # infrastructure after admin approval, so an operator must opt in per
    # deployment. Enforced at the route boundary, mirroring
    # ai_write_tools_enabled.
    ai_recipe_authoring_enabled: bool = False
    # Bounded auto-repair: total drafting attempts (the initial draft plus
    # repair rounds fed the validator's report) one request may spend.
    ai_recipe_max_attempts: int = 3
    # The AI assistant for administrators (ADR 0020, issue #2592): an admin describes
    # devices, reads the plan, and confirms it. Default off, refused at the route boundary
    # like the flag above; its writes carry the admin's own token, never the internal one.
    ai_admin_assistant_enabled: bool = False
    # The recipe validator is execution's internal endpoint, authenticated
    # with X-Internal-Token; this service historically ran on forwarded user
    # JWTs only, so the token is new here and must match the stack-wide value.
    internal_api_token: str = ""

    # Lab purpose classification (issue #646 phase 2, ADR 0013 points 8-11).
    # Default off: both classify endpoints 403 with a pinned detail when this
    # is false, enforced at the route boundary exactly like
    # ai_recipe_authoring_enabled. The reservations service's end-of-
    # reservation reconciler treats that 403 as "feature off" and skips the
    # tick without counting an attempt.
    ai_purpose_classification_enabled: bool = False
    # Whether the end-of-reservation pass includes reservation assistant
    # transcripts as a classifier signal (default true, per the ADR
    # decision to use them). Privacy note (ADR 0013 point 11): assistant
    # transcripts are user-authored chat already sent to the configured
    # provider once; the classifier sends them again, to the same provider,
    # alongside the reservation's own metadata. A deployment that must not
    # resend user text sets this false. Never affects the preview pass,
    # which has no reservation yet and therefore no transcript to send.
    ai_purpose_include_transcripts: bool = True

    # Cabling-aware device resolution for the topology generator. The
    # resolver fetches this many AVAILABLE candidate devices per proposed
    # template (never fewer than the number of roles of that template) and
    # searches for a combination the cabling graph can actually connect.
    # Larger means a better chance of finding a wiring in a sparsely cabled
    # lab, at the cost of more pathfind pairs (worst case quadratic in this
    # value per edge); the cap keeps that bounded.
    ai_resolver_candidates_per_template: int = Field(default=8, ge=1, le=50)
    # Hard ceiling on candidate trials in the backtracking search. Reaching it
    # reports the proposal infeasible rather than running longer: a bounded
    # wrong answer the user can act on beats an unbounded request.
    ai_resolver_max_search_steps: int = Field(default=5000, ge=1)
    # Reservations' start-now grace (RESERVATION_START_GRACE_SECONDS, the same
    # variable reservations reads): a generation window starting within it of now
    # offers only devices that are AVAILABLE now, since a create that starts now
    # refuses an exclusive device in any other status (RES-CREATE-11, issue #1948).
    reservation_start_grace_seconds: int = Field(default=300, ge=0)
    # Reservations' other two window bounds, read from the same variables so a
    # generate window a create would refuse is refused before anything is read,
    # with the create's sentence (AI-GEN-1, issue #1948): the longest window
    # (RES-CREATE-5) and how far ahead of now a start may be (RES-CREATE-19). 0
    # disables either, as in reservations.
    reservation_max_duration_seconds: int = Field(default=30 * 24 * 3600, ge=0)
    reservation_max_start_ahead_seconds: int = Field(default=365 * 24 * 3600, ge=0)
    # Execution's bound on a configure's driver call (EXECUTION_TIMEOUT_SECONDS, the
    # same variable execution reads, issue #2042): a commit's configuration push
    # waits that long plus CONFIGURE_PUSH_MARGIN_SECONDS for execution's answer
    # (AI-COMMIT-16), so a configure still inside execution's bound is not cut
    # off by the push's own read timeout (AI_COMMIT_CONFIG_DEADLINE_S can still end it).
    # tests/unit/test_execution_timeout_parity.py pins the two defaults.
    execution_timeout_seconds: int = 30
    # The most seconds all of one commit's configuration pushes may take together
    # (AI-COMMIT-20, issue #2042); a device not reached by then is answered
    # `skipped` and one in flight `unknown`.
    ai_commit_config_deadline_s: float = Field(default=300.0, gt=0)

    inventory_service_url: str = "http://inventory:8000"
    cabling_service_url: str = "http://cabling:8000"
    reservations_service_url: str = "http://reservations:8000"
    execution_service_url: str = "http://execution:8000"

    log_level: str = "INFO"

    @field_validator("assistant_conversation_ttl_hours")
    @classmethod
    def _validate_assistant_conversation_ttl_hours(cls, v: int) -> int:
        if v <= 0:
            raise ValueError(
                "assistant_conversation_ttl_hours must be a positive integer "
                f"(got {v}); 0 or negative would expire every conversation instantly"
            )
        return v


settings = Settings()


LEGACY_ANTHROPIC_ENV_WARNING = (
    "ANTHROPIC_API_KEY is set but is not honored by ai-orchestrator and has no "
    "effect; set AI_API_KEY instead. AI features remain disabled until "
    "AI_API_KEY is set."
)


def warn_if_anthropic_api_key_unused() -> None:
    """Log once if ANTHROPIC_API_KEY is set while AI_API_KEY is blank.

    ANTHROPIC_API_KEY was documented as a one-release fallback for AI_API_KEY,
    but no code ever read it (issue #339), so an operator relying on it got no
    AI features with no signal why. Call once from app.main at process
    startup; never call this per-request.
    """
    if settings.anthropic_api_key and not settings.ai_api_key:
        logger.warning(LEGACY_ANTHROPIC_ENV_WARNING)


DEADLINE_BELOW_REQUEST_WARNING = (
    "AI_STRUCTURED_DEADLINE_S ({deadline:g}) is below AI_STRUCTURED_CALL_TIMEOUT_S "
    "({timeout:g}); each model request ends at the deadline, so the deadline is the "
    "real per-request bound. Raise it to at least the per-request value."
)
COMMIT_DEADLINE_BELOW_PUSH_WARNING = (
    "AI_COMMIT_CONFIG_DEADLINE_S ({deadline:g}) is below EXECUTION_TIMEOUT_SECONDS plus "
    "{margin:g} ({push:g}); a configure that uses its whole bound is cut off at the "
    "deadline and reported unknown. Raise it to at least {push:g}."
)


def warn_if_deadlines_below_their_request_bounds() -> None:
    """Log once per deadline that is set below the bound of one request under it.

    A deadline smaller than the per-request bound makes the deadline the real
    bound of every request and leaves the per-request value unreachable:
    AI_STRUCTURED_DEADLINE_S under AI_STRUCTURED_CALL_TIMEOUT_S (AI-PROV-22), and
    AI_COMMIT_CONFIG_DEADLINE_S under the wait of one configuration push, execution's
    configure bound plus CONFIGURE_PUSH_MARGIN_SECONDS (AI-COMMIT-16, AI-COMMIT-20).
    The values are used as set; this only says so. Numbers only in the text. Call
    once from app.main at process startup; never call this per-request.
    """
    # Imported here: the committer reads `settings` from this module.
    from app.services.committer import CONFIGURE_PUSH_MARGIN_SECONDS

    if settings.ai_structured_deadline_s < settings.ai_structured_call_timeout_s:
        logger.warning(
            DEADLINE_BELOW_REQUEST_WARNING.format(
                deadline=settings.ai_structured_deadline_s,
                timeout=settings.ai_structured_call_timeout_s,
            )
        )
    push_s = settings.execution_timeout_seconds + CONFIGURE_PUSH_MARGIN_SECONDS
    if settings.ai_commit_config_deadline_s < push_s:
        logger.warning(
            COMMIT_DEADLINE_BELOW_PUSH_WARNING.format(
                deadline=settings.ai_commit_config_deadline_s,
                margin=CONFIGURE_PUSH_MARGIN_SECONDS,
                push=push_s,
            )
        )
