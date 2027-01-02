"""
AI Orchestrator Service

Proposes lab topologies from natural-language prompts and answers free-text
questions about active reservations by calling a configurable LLM provider.
Two backends are supported via AI_PROVIDER: "anthropic" (the AsyncAnthropic
SDK against Anthropic's API) and "openai_compat" (the AsyncOpenAI SDK
against any compatible chat-completions endpoint, including vLLM, Ollama,
LM Studio, OpenAI proper, and Azure OpenAI). Eleven AI routes (generate, the
buffered and streaming reservation assistant, suggest-identity, recipe draft
and refine, the device plan's draft, refine, and draft from a table, and the two
purpose-classification routes) gate on
ai_is_configured() and 503 when the provider is not configured; the draft from a
table does so only when the request brings no mapping of its columns. The AI is called with tool_use
and a strict input_schema so the topology-generation response is structured
JSON. Proposed roles are validated against the live inventory summary and
resolved to concrete AVAILABLE devices using the caller's JWT so device
visibility rules apply.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from herd_common.api_pages import add_api_pages
from herd_common.cors import add_cors_middleware
from herd_common.exact_paths import answer_exact_paths
from herd_common.logging import RequestLoggingMiddleware, setup_logging
from herd_common.schema_init import create_all_and_stamp
from herd_common.validation_errors import install_validation_errors
from herd_common.version import add_version_route, service_version

from app.config import (
    settings,
    warn_if_anthropic_api_key_unused,
    warn_if_deadlines_below_their_request_bounds,
)
from app.database import AsyncSessionLocal, Base, engine
from app.routes.commit import router as commit_router
from app.routes.device_plan_groups import router as device_plan_groups_router
from app.routes.device_plan_tables import router as device_plan_tables_router
from app.routes.device_plan_templates import router as device_plan_templates_router
from app.routes.device_plans import router as device_plans_router
from app.routes.generate import router as generate_router
from app.routes.purpose_classification import router as purpose_classification_router
from app.routes.quota import router as quota_router
from app.routes.recipes import router as recipes_router
from app.routes.reservation_assistant import drain_turns
from app.routes.reservation_assistant import router as reservation_assistant_router
from app.routes.template_identity import router as template_identity_router
from app.routes.usage import router as usage_router
from app.services import capped_child, conversation_turn
from app.services.ai_client import ai_is_configured, get_provider_construction_status
from app.services.docs_sources import log_source_summary
from app.tasks.conversation_sweeper import conversation_sweeper_loop

setup_logging("ai-orchestrator", level=settings.log_level)

logger = logging.getLogger(__name__)

# Fires once at process startup, not per-request; see app/config.py.
warn_if_anthropic_api_key_unused()
warn_if_deadlines_below_their_request_bounds()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Create the schema if missing, then the tables on a fresh schema, or upgrade a
    # stamped one to this build's Alembic head (create_all_and_stamp, issue #1349).
    if settings.db_schema and settings.database_url.startswith("postgresql"):
        from sqlalchemy import text

        async with engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {settings.db_schema}"))
    await create_all_and_stamp(
        engine,
        Base.metadata,
        schema=settings.db_schema,
        script_location=Path(__file__).resolve().parents[1] / "migrations",
        log=logger,
        service="ai-orchestrator",
        migrate=settings.db_migrate_on_start,
    )

    # A process that was killed left its running turns' conversations held (AI-CONV-14).
    async with AsyncSessionLocal() as db:
        await conversation_turn.end_holds_of_before(db)

    # Builds the documentation-source registry once at startup so an
    # unreadable corpus directory is reported here, not on a user's first
    # question (ADR 0015). A bad entry is skipped, never fatal.
    log_source_summary()

    sweeper_task = asyncio.create_task(
        conversation_sweeper_loop(interval_seconds=settings.assistant_sweeper_interval_seconds)
    )
    try:
        yield
    finally:
        sweeper_task.cancel()
        try:
            await sweeper_task
        except asyncio.CancelledError:
            pass
        # The turns the server cancelled are recorded before the loop closes (issue #2471).
        await drain_turns()
        # Every capped-child start and reap ends, or the bound passes, before the loop
        # closes: a start pending at the close hangs it on CPython 3.12 (issue #1741).
        await capped_child.drain(capped_child.SHUTDOWN_DRAIN_SECONDS)


app = FastAPI(
    title="HERD AI Orchestrator Service",
    description="LLM-driven topology construction and device configuration",
    version=service_version("herd-ai-orchestrator"),
    lifespan=lifespan,
    openapi_url=None,
)

# The description and its pages, which work under the gateway's prefix (issue #2335).
add_api_pages(app)

# A route answers at its own path; any other path is a 404 (herd_common.exact_paths).
answer_exact_paths(app)

add_cors_middleware(app, settings.cors_origins)

app.add_middleware(RequestLoggingMiddleware)

# Every 422 is `{type, loc, msg}`: never the submitted `input` or `ctx`, and never
# a 500 on a lone surrogate (herd_common.validation_errors).
# Every request body is bounded at MAX_REQUEST_BODY_BYTES (a 413 before it is read
# past the limit, before authentication; upload routes add their own bound).
install_validation_errors(app, max_body_bytes=settings.max_request_body_bytes)

app.include_router(generate_router)
app.include_router(commit_router)
app.include_router(reservation_assistant_router)
app.include_router(template_identity_router)
app.include_router(quota_router)
app.include_router(usage_router)
app.include_router(recipes_router)
app.include_router(device_plans_router)
app.include_router(device_plan_tables_router)
app.include_router(device_plan_templates_router)
app.include_router(device_plan_groups_router)
app.include_router(purpose_classification_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "ai-orchestrator"}


add_version_route(app, service="ai-orchestrator", distribution="herd-ai-orchestrator")


@app.get("/status")
async def ai_status():
    # ai_is_configured() only checks settings; a provider that looks
    # configured can still fail to CONSTRUCT (issue #280's bad ai_ca_cert
    # path, issue #592's SDK/http-client mismatch). Probe construction (cached,
    # see get_provider_construction_status) only when settings say configured,
    # so an unconfigured provider stays a plain enabled: false with no
    # construction attempt.
    configured = ai_is_configured()
    degraded = False
    reason: str | None = None
    if configured:
        degraded, reason = get_provider_construction_status()
    return {
        "enabled": configured and not degraded,
        "provider": settings.ai_provider,
        "model": settings.ai_model,
        # Conditional-UI signal for the DriversPage panel (ADR 0005): the
        # feature is usable only when this AND enabled are both true.
        "recipe_authoring": settings.ai_recipe_authoring_enabled,
        # Conditional-UI signal for the administrators' assistant (ADR 0020): the setting as
        # it is. Drafting also needs `enabled`; reading and confirming a plan do not.
        "admin_assistant": settings.ai_admin_assistant_enabled,
        # Additive (issue #606): degraded means settings looked sufficient but
        # provider construction still failed; reason is the exception CLASS
        # NAME only, never the message, which can carry a base URL or key
        # material. Always present so the frontend/docs shape is stable.
        "degraded": degraded,
        "reason": reason,
        # Additive (issue #646 phase 2): conditional-UI signal for the create
        # modal's AI-suggested purpose preview. True only when the flag is on
        # AND the provider is configured and not degraded, i.e. exactly
        # `enabled and ai_purpose_classification_enabled` (a caller checking
        # only this field never needs to also check `enabled`).
        "purpose_classification": (configured and not degraded)
        and settings.ai_purpose_classification_enabled,
        # Additive (issue #1948): the window bounds POST /generate judges a window
        # by (AI-GEN-1), so the generate dialog refuses the same windows with the
        # same sentences before it sends one. Reservations' own variables, read
        # here from the same environment; 0 disables the ahead and duration bounds.
        "generation_window": {
            "start_grace_seconds": settings.reservation_start_grace_seconds,
            "max_start_ahead_seconds": settings.reservation_max_start_ahead_seconds,
            "max_duration_seconds": settings.reservation_max_duration_seconds,
        },
    }
