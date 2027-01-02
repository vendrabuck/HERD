# AI features specification

| | |
|---|---|
| Area prefix | `AI` (used in rule identifiers, for example `AI-GEN-1`) |
| Last full review | 2026-10-06 |
| Owning services | ai-orchestrator (`services/ai-orchestrator/`), and the frontend surfaces that call it |
| Other services involved | inventory (templates, devices, ports, config versions, apply jobs), cabling (pathfinding, topologies, validation, forks), reservations (reservation reads, reservation create, the purpose sweep that calls this service), execution (`POST /execute`, execution runs, recipe package validation), auth (JWT only), the configured LLM provider (external) |
| Design records | [ADR 0005](../design/0005-ai-recipe-authoring.md), [ADR 0012](../design/0012-network-element-objects.md), [ADR 0013](../design/0013-lab-purpose-classification.md), [ADR 0015](../design/0015-assistant-docs-lookup.md), [ADR 0020](../design/0020-an-assistant-for-administrators.md); ADR 0006 for port choice ([0006](../design/0006-fork-reconcile-and-as-built.md)) |
| Related guides | [AI_GENERATE.md](../AI_GENERATE.md), [AI_ASSISTANT.md](../AI_ASSISTANT.md), [AI_PROVIDERS.md](../AI_PROVIDERS.md), [AI_RECIPES.md](../AI_RECIPES.md), [AI_PURPOSE_CLASSIFICATION.md](../AI_PURPOSE_CLASSIFICATION.md), [ENV_VARS.md](../ENV_VARS.md), [ROLES.md](../ROLES.md) |

All API paths below are the ai-orchestrator service's own paths. Through the gateway they
are prefixed with `/api/ai` (for example `POST /api/ai/generate`).

## 1. Purpose

The AI features let a person describe what they want in plain words and have HERD do the
tedious part: propose a lab topology built from devices that are actually free and cabled
together, answer questions about a running reservation (and, when an operator allows it,
prepare a configuration change for the user to review), draft a hypervisor recipe for an
administrator to review, draft a plan of new devices, or the structure of a new device template, from an
administrator's description, suggest a hardware identity for a device template, and suggest why a reservation exists. A
model never commits anything on its own: a human accepts a proposal, confirms an apply or a
plan, or approves an upload. The area does not provision wiring,
apply configuration, store topologies, or book reservations itself; it asks the owning
services, with the caller's own token, and those services decide.

## 2. Actors and permissions

The endpoint matrix is in [ROLES.md](../ROLES.md). The rules that go beyond role are
numbered rules in section 8; section 5 names the caller condition for each route. An
unauthenticated caller gets 401 on every route except `GET /status`, `GET /health`, and
`GET /version`, and except where a default-off feature flag answers first (AI-RECIPE-3,
AI-PURPOSE-1, AI-PLAN-1).

| Actor | May | May not |
|---|---|---|
| User | Read the AI status; generate a topology proposal from devices they can see; commit a proposal (upstream services check their JWT); talk to the assistant about a reservation they own; read their own quota; ask for a purpose preview when the feature is on | Suggest a template identity; draft recipes; read the usage report; use the assistant on another user's reservation |
| Admin | Everything a user may; suggest a template identity; draft, refine, and read recipe drafts when the feature is on; draft, refine, and confirm plans of devices, read every confirmed one, and ask for the structure of a new template, when that feature is on; read the usage report | Use the assistant on another user's reservation (the seed read answers 404, AI-CONV-1) |
| Superadmin | Same as admin | Same as admin |
| Another service (internal token) | Ask for an end-of-reservation purpose classification (section 7) | Any user-facing route |

## 3. Concepts and data

| Concept | Meaning | Owner | Stored in |
|---|---|---|---|
| Provider | The configured LLM backend, `anthropic` or `openai_compat`, built per request behind the `LLMProvider` protocol | ai-orchestrator | not stored; settings |
| Proposal | A model's topology suggestion: roles over template names, edges between roles, optional network elements, each role resolved to a concrete inventory device | ai-orchestrator | not stored; returned to the browser |
| Commit | Turning an accepted proposal into a cabling topology and a reservation | cabling and reservations | their own tables; `topology_id` and `reservation_id` are bare ids |
| Conversation | One multi-turn assistant thread, scoped to one user and one reservation. `reservation_id` and `user_id` are bare ids with no foreign key | ai-orchestrator | `assistant_conversations` (`AssistantConversation` in `services/ai-orchestrator/app/models/conversation.py`) |
| Hold | What keeps the other questions of a conversation out while one is answered; it ends by itself (AI-CONV-14) | ai-orchestrator | `turn_id` and `turn_held_until` of `assistant_conversations` |
| Message | One stored turn part: `USER`, `ASSISTANT`, or `TOOL` content blocks, replayed to the provider as AI-CONV-7 says | ai-orchestrator | `assistant_messages` (`AssistantMessage`) |
| Side effect | A durable write a write tool made during a turn (a stored configuration version or a scheduled dry run) | ai-orchestrator (in memory per turn); the write itself is inventory's | `ToolCallRecord.side_effect`, on the record of the call that made it, not persisted |
| Write of unknown outcome | A write tool's POST that was sent, or may have been sent, and whose outcome is not known; never also a side effect | ai-orchestrator (in memory per turn) | `ToolCallRecord.outcome_unknown`, on the record of the call, not persisted |
| Daily usage | Input and output tokens one user spent on one UTC day, plus cache counters | ai-orchestrator | `ai_usage` (`AIUsage` in `services/ai-orchestrator/app/models/ai_usage.py`) |
| Recipe draft | An AI-drafted hypervisor driver package awaiting admin review, with its validation report | ai-orchestrator | `recipe_drafts` (`RecipeDraft` in `services/ai-orchestrator/app/models/recipe_draft.py`) |
| Device plan | The rows of devices drafted from an administrator's text or copied from their table, as inventory's rehearsal judged them, and, once confirmed, by whom, when, which requests the confirm sent, and what became of each row (AI-PLAN-9, AI-PLAN-13, AI-NEW-7). The template and the person are bare ids with their names beside them | ai-orchestrator | `device_plans` (`DevicePlan` in `services/ai-orchestrator/app/models/device_plan.py`) |
| Documentation source | A named read-only corpus (`herd-manual` or an operator directory) or the allowlisted web | ai-orchestrator | files on disk; an in-memory index |
| Purpose classification | A probability distribution over the caller's purpose categories plus a rationale | reservations stores it (`reservations.md`) | `reservations.purpose_suggestion` |

## 4. State model

A device plan has a `state` (issue #2592):

| From | To | Who and when | Rule |
|---|---|---|---|
| (new) | `open` | a draft, a refinement, a plan of the rest, or a new template, once it is rehearsed | AI-PLAN-8, AI-NEW-13 |
| `open` | `confirmed` | its person's confirm, by a compare-and-swap committed before the import is sent | AI-PLAN-11 |
| `confirmed` | `done` | the confirm, once its last request ended; or the first reader after the time of every step it marked, who closes it | AI-PLAN-14, AI-NEW-8 |
| `open` | deleted | the sweeper, 24 hours after the plan was made | AI-PLAN-16 |

Nothing else in this area carries a status column or guards a status write. A conversation is
created, appended to, trimmed (AI-CONV-8), and deleted by the sweeper (AI-CONV-9); a recipe
draft carries a `valid` flag that each drafting run recomputes (AI-RECIPE-9); the status
route's construction probe is a cache, not a state (AI-PROV-7). Reservation status belongs
to `reservations.md`.

## 5. API surface

| Method | Path | Who may call | Success | Rules |
|---|---|---|---|---|
| GET | `/status` | anyone, no token | 200 | AI-PROV-5, AI-PROV-6, AI-PROV-7, AI-PROV-8 |
| POST | `/generate` | any signed-in user | 200 | AI-PROV-2, AI-PROV-22, AI-PROV-23, AI-GEN-1 to AI-GEN-23, AI-UPLOAD-1 to AI-UPLOAD-28, AI-RESOLVE-1 to AI-RESOLVE-16, AI-QUOTA-2 |
| POST | `/commit` | any signed-in user; upstream services apply their own rules to the caller's JWT | 200 | AI-COMMIT-1 to AI-COMMIT-23 |
| POST | `/reservations/{id}/assistant` | the reservation's owner (first turn); the conversation's creator on the same reservation (later turns) | 200 | AI-PROV-2, AI-CONV-1 to AI-CONV-14, AI-LOOP-1 to AI-LOOP-9, AI-TURN-1 to AI-TURN-13, AI-STREAM-8, AI-STREAM-9, AI-TOOL-1 to AI-TOOL-18, AI-WRITE-1 to AI-WRITE-8 |
| POST | `/reservations/{id}/assistant/stream` | as above | 200 (`text/event-stream`) | AI-PROV-2, AI-CONV-1 to AI-CONV-14, AI-LOOP-1 to AI-LOOP-9, AI-TURN-2 to AI-TURN-4, AI-TURN-6 to AI-TURN-8, AI-TURN-10 to AI-TURN-13, AI-STREAM-1 to AI-STREAM-9, AI-TOOL-1 to AI-TOOL-18, AI-WRITE-1 to AI-WRITE-8 |
| POST | `/templates/suggest-identity` | admin or superadmin | 200 | AI-PROV-2, AI-IDENT-1 to AI-IDENT-5, AI-QUOTA-2 |
| GET | `/quota` | any signed-in user (own usage) | 200 | AI-QUOTA-7 |
| GET | `/usage` | admin or superadmin | 200 | AI-QUOTA-8 |
| POST | `/recipes/draft` | admin or superadmin, feature on | 200 | AI-RECIPE-1 to AI-RECIPE-9, AI-RECIPE-12 to AI-RECIPE-14 |
| POST | `/recipes/draft/{id}/refine` | admin or superadmin, feature on | 200 | AI-RECIPE-1 to AI-RECIPE-4, AI-RECIPE-8 to AI-RECIPE-11, AI-RECIPE-13, AI-RECIPE-14 |
| GET | `/recipes/draft/{id}` | admin or superadmin, feature on | 200 | AI-RECIPE-1 to AI-RECIPE-3, AI-RECIPE-10, AI-RECIPE-11, AI-RECIPE-12 |
| POST | `/admin/plans` | admin or superadmin, feature on | 201 | AI-PLAN-1 to AI-PLAN-8, AI-PLAN-10, AI-PLAN-17, AI-QUOTA-2 |
| POST | `/admin/plans/table/columns` | admin or superadmin, feature on | 200 | AI-TABLE-1, AI-TABLE-3 to AI-TABLE-6, AI-TABLE-13, AI-PLAN-1, AI-PLAN-2, AI-PLAN-4, AI-NEW-19 |
| POST | `/admin/plans/table` | admin or superadmin, feature on | 201 | AI-TABLE-1 to AI-TABLE-11, AI-TABLE-13, AI-PLAN-1 to AI-PLAN-4, AI-PLAN-8 to AI-PLAN-10, AI-PLAN-17, AI-NEW-19 to AI-NEW-21, AI-QUOTA-2 |
| POST | `/admin/plans/template/proposal` | admin or superadmin, feature on | 200 | AI-NEW-1 to AI-NEW-6, AI-PLAN-1, AI-PLAN-2, AI-PLAN-5, AI-QUOTA-2 |
| POST | `/admin/plans/template` | admin or superadmin, feature on | 201 | AI-NEW-10 to AI-NEW-14, AI-NEW-18, AI-PLAN-1, AI-PLAN-2, AI-PLAN-10 |
| POST | `/admin/plans/{id}/devices` | the plan's person, feature on | 201 | AI-NEW-19 to AI-NEW-21, AI-PLAN-1 to AI-PLAN-7, AI-PLAN-9, AI-PLAN-10, AI-PLAN-16, AI-QUOTA-2 |
| POST | `/admin/plans/{id}/groups` | the plan's person, feature on | 201 | AI-NEW-25 to AI-NEW-28, AI-PLAN-1, AI-PLAN-2, AI-PLAN-8 to AI-PLAN-10, AI-PLAN-16 |
| POST | `/admin/plans/{id}/refine` | the plan's person, feature on | 201 | AI-PLAN-1 to AI-PLAN-10, AI-PLAN-16, AI-PLAN-17, AI-NEW-18, AI-NEW-19, AI-NEW-32, AI-QUOTA-2 |
| POST | `/admin/plans/{id}/again` | the plan's person, feature on | 201 | AI-PLAN-1, AI-PLAN-2, AI-PLAN-4, AI-PLAN-8, AI-PLAN-10, AI-PLAN-14 to AI-PLAN-17, AI-NEW-18, AI-NEW-24, AI-NEW-32 |
| POST | `/admin/plans/{id}/confirm` | the plan's person, feature on | 200 | AI-PLAN-1, AI-PLAN-2, AI-PLAN-9 to AI-PLAN-14, AI-PLAN-16, AI-PLAN-17, AI-NEW-7 to AI-NEW-9, AI-NEW-12, AI-NEW-14 to AI-NEW-17, AI-NEW-22, AI-NEW-23, AI-NEW-27, AI-NEW-29 to AI-NEW-31 |
| GET | `/admin/plans` | admin or superadmin, feature on; own plans and confirmed ones | 200 | AI-PLAN-1, AI-PLAN-2, AI-PLAN-14, AI-PLAN-16 |
| GET | `/admin/plans/{id}` | admin or superadmin, feature on; an own plan or a confirmed one | 200 | AI-PLAN-1, AI-PLAN-2, AI-PLAN-10, AI-PLAN-14, AI-PLAN-16 |
| POST | `/classify-purpose/preview` | any signed-in user, feature on | 200 | AI-PURPOSE-1, AI-PURPOSE-3, AI-PURPOSE-4, AI-PURPOSE-5, AI-PURPOSE-7, AI-PURPOSE-10 to AI-PURPOSE-13 |

`GET /health` and `GET /version` are the service-wide health and build routes
(`operations-and-observability.md`). The request and response bodies are the pydantic
models in `services/ai-orchestrator/app/schemas/` and the two route-local models in
`services/ai-orchestrator/app/routes/recipes.py` and
`services/ai-orchestrator/app/routes/template_identity.py`.

## 6. Events

None. This area publishes no event and consumes none.

## 7. Internal API

| Method | Path | Auth | Caller | Answers | Rules |
|---|---|---|---|---|---|
| POST | `/internal/classify-purpose` | `X-Internal-Token` | reservations (the purpose sweep and the Classify now route) | `PurposeClassification` with `pass` = `end` | AI-PURPOSE-1, AI-PURPOSE-2, AI-PURPOSE-3, AI-PURPOSE-4, AI-PURPOSE-6 to AI-PURPOSE-14 |

How reservations reads each answer (feature off, the word of AI-PURPOSE-14, timeout, attempt
counting) is specified in `reservations.md` (RES-PURPOSE-5 to RES-PURPOSE-8 and RES-PURPOSE-13).

## 8. Features

### 8.1 Provider layer and the AI status

**What it does.** An operator points HERD at either Anthropic's API (or a local endpoint
that speaks its format) or any OpenAI-compatible endpoint. Every page asks one
unauthenticated status route whether AI is usable and hides the AI buttons when it is not.

**Surfaces.** Settings in `services/ai-orchestrator/app/config.py`; the client in
`services/ai-orchestrator/app/services/ai_client.py`; providers under
`services/ai-orchestrator/app/services/providers/`; route `GET /status`; frontend hook
`useAIStatus` in `frontend/src/api/ai.ts` (cached five minutes).

**Rules.**

- **AI-PROV-1.** The provider counts as configured when `AI_PROVIDER` is `anthropic` and
  `AI_API_KEY` or `AI_BASE_URL` is non-empty, or `AI_PROVIDER` is `openai_compat` and
  `AI_BASE_URL` is non-empty; any other provider value counts as unconfigured. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`ai_is_configured`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_is_configured.py` (`test_anthropic_configured_with_key_only`, `test_anthropic_configured_with_base_url_only`, `test_anthropic_unconfigured_when_key_and_base_url_blank`, `test_openai_compat_configured_with_base_url_only`, `test_openai_compat_unconfigured_without_base_url`); `services/ai-orchestrator/tests/test_status.py` (`test_status_disabled_for_unknown_provider`)
- **AI-PROV-2.** Every route that calls the model (generate, both assistant routes,
  suggest-identity, recipe draft and refine, device plan draft and refine, the draft from a table
  unless it brings its own mapping (AI-TABLE-1), both purpose routes) answers 503
  `AI orchestrator is not configured` when the provider is unconfigured, before any
  provider call. \
  Enforced in: `services/ai-orchestrator/app/routes/generate.py` (`generate`); `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_begin_turn`); `services/ai-orchestrator/app/routes/template_identity.py` (`suggest_identity`); `services/ai-orchestrator/app/routes/recipes.py` (`_run_authoring`); `services/ai-orchestrator/app/routes/purpose_classification.py` (`_gate_before_gather`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_503_when_key_blank`); `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_503_when_api_key_blank`, `test_stream_503_when_api_key_blank`); `services/ai-orchestrator/tests/test_template_identity_route.py` (`test_suggest_identity_503_when_key_blank`); `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_unconfigured_503_pinned`); `services/ai-orchestrator/tests/test_purpose_classification_routes.py` (`test_preview_503_when_unconfigured`, `test_internal_503_when_unconfigured`)
- **AI-PROV-3.** The provider is constructed per request by a dependency that runs before
  the route's own check; an unrecognized provider value or a constructor that raises (for
  example a missing `AI_CA_CERT` file) answers the same 503 detail, never 500, and the
  exception text is only logged. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`get_ai_client`, `_build_provider`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_is_configured.py` (`test_get_ai_client_503_on_unknown_provider`, `test_get_ai_client_503_on_construction_failure`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_503_on_unknown_provider`, `test_generate_503_on_construction_failure`); `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_503_on_unknown_provider`)
- **AI-PROV-4.** A provider error that is not already an `AIError` is wrapped as `AIError`
  by the client, which every route maps to a fixed 502 detail. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`_call_provider`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_propose_topology_wraps_provider_exceptions_as_aierror`, `test_tool_loop_wraps_provider_sdk_error_as_aierror`)
- **AI-PROV-5.** `GET /status` needs no token and answers exactly the keys `enabled`,
  `provider`, `model`, `recipe_authoring`, `admin_assistant` (AI-PLAN-1), `degraded`, `reason`,
  `purpose_classification`, and `generation_window`. `generation_window` is
  `{start_grace_seconds, max_start_ahead_seconds, max_duration_seconds}`, the three
  window bounds AI-GEN-1 judges a generate window by, from this service's settings,
  answered whether or not the provider is configured (issue #1948). \
  Enforced in: `services/ai-orchestrator/app/main.py` (`ai_status`) \
  Pinned by: `tests/integration/test_ai_provider_wiring.py` (`test_ai_status_is_unauthenticated`, `test_ai_status_payload_shape_is_stable`, `test_ai_status_on_the_mock_reports_the_configured_provider_exactly`); `services/ai-orchestrator/tests/test_status.py` (`test_status_reports_the_window_bounds_generate_judges`); `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_stack_twin_status_reports_the_configured_provider_exactly`)
- **AI-PROV-6.** When the settings look configured, the status route probes provider
  construction; a failed probe reports `enabled: false`, `degraded: true`, and `reason`
  set to the exception's class name only, never its message. Unconfigured settings report
  `enabled: false` and `degraded: false`. \
  Enforced in: `services/ai-orchestrator/app/main.py` (`ai_status`); `services/ai-orchestrator/app/services/ai_client.py` (`_ProviderConstructionCache`, `get_provider_construction_status`) \
  Pinned by: `services/ai-orchestrator/tests/test_status.py` (`test_status_degraded_when_construction_raises`, `test_status_construction_failure_reason_is_real_exception_class`, `test_status_disabled_when_anthropic_key_blank`)
- **AI-PROV-7.** The probe result is cached for 30 seconds on a monotonic clock, so a
  broken or repaired provider shows on the status route within that window. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`_ProviderConstructionCache`) \
  Pinned by: `services/ai-orchestrator/tests/test_status.py` (`test_construction_cache_reuses_result_within_ttl`, `test_construction_cache_reconstructs_after_ttl_expires`, `test_status_construction_success_after_previous_failure_reports_ok`)
- **AI-PROV-8.** `recipe_authoring` reports `AI_RECIPE_AUTHORING_ENABLED` as set;
  `purpose_classification` is true only when the provider is enabled and not degraded and
  `AI_PURPOSE_CLASSIFICATION_ENABLED` is set. \
  Enforced in: `services/ai-orchestrator/app/main.py` (`ai_status`) \
  Pinned by: `services/ai-orchestrator/tests/test_status.py` (`test_status_purpose_classification_true_only_when_flag_and_enabled`, `test_status_purpose_classification_false_when_unconfigured_even_with_flag_on`); `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_status_reports_recipe_authoring_flag`)
- **AI-PROV-9.** Streaming is optional per provider: the anthropic provider streams; the
  openai_compat provider has no `call_stream`, so the streaming assistant runs the
  loop buffered and emits the finished answer as tokens followed by `done`. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`answer_reservation_question_streaming`, `_whole_answer_events`); `services/ai-orchestrator/app/services/providers/anthropic_provider.py` (`call_stream`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_streaming_falls_back_when_provider_lacks_call_stream`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_provider_that_cannot_stream_sends_no_status_and_the_answers_text`)
- **AI-PROV-10.** Both providers turn a connection, DNS, TLS, or transport failure into
  `AIProviderUnavailableError` (routes answer 503 `AI provider is unreachable`), while an
  API error from a live endpoint (auth, 4xx, 5xx) stays an ordinary error. \
  Enforced in: `services/ai-orchestrator/app/services/providers/anthropic_provider.py` (`call`, `call_stream`); `services/ai-orchestrator/app/services/providers/openai_provider.py` (`call`) \
  Pinned by: `services/ai-orchestrator/tests/test_anthropic_provider.py` (`test_call_maps_connection_error_to_unavailable`, `test_call_maps_raw_httpx2_transport_error_to_unavailable`, `test_call_stream_maps_connection_error_to_unavailable`, `test_call_propagates_sdk_exceptions`); `services/ai-orchestrator/tests/test_openai_provider.py` (`test_call_maps_connection_error_to_unavailable`, `test_call_maps_raw_httpx_transport_error_to_unavailable`, `test_call_propagates_sdk_exceptions`)
- **AI-PROV-11.** A provider call given a timeout that it exceeds raises
  `AICallTimeoutError`, an `AIError`, with the text `AI call exceeded <N>s`. \
  Enforced in: `services/ai-orchestrator/app/services/providers/anthropic_provider.py` (`call`); `services/ai-orchestrator/app/services/providers/openai_provider.py` (`call`) \
  Pinned by: `services/ai-orchestrator/tests/test_anthropic_provider.py` (`test_call_raises_aierror_on_timeout`); `services/ai-orchestrator/tests/test_openai_provider.py` (`test_call_raises_aierror_on_timeout`)
- **AI-PROV-12.** TLS to the provider: with `AI_CA_CERT` set, verification uses that bundle
  and stays on; otherwise `AI_TLS_VERIFY=false` disables verification; otherwise the SDK
  default applies. Both providers follow this order. \
  Enforced in: `services/ai-orchestrator/app/services/providers/anthropic_provider.py` (`_build_anthropic_http_client`); `services/ai-orchestrator/app/services/providers/openai_provider.py` (`_build_http_client`) \
  Pinned by: `services/ai-orchestrator/tests/test_anthropic_provider.py` (`test_build_http_client_ca_cert_verifies_against_bundle_and_takes_precedence`, `test_build_http_client_verify_tls_false_returns_non_verifying_client`, `test_build_http_client_default_returns_none`); `services/ai-orchestrator/tests/test_openai_provider.py` (`test_ca_cert_verifies_against_bundle_and_takes_precedence`, `test_verify_tls_false_injects_non_verifying_http_client`)
- **AI-PROV-13.** The openai_compat provider sends a blank `AI_API_KEY` as the placeholder
  `EMPTY`. \
  Enforced in: `services/ai-orchestrator/app/services/providers/openai_provider.py` (`OpenAICompatProvider`) \
  Pinned by: `services/ai-orchestrator/tests/test_openai_provider.py` (`test_blank_api_key_becomes_empty_placeholder`)
- **AI-PROV-14.** Stop reasons are normalized to `end_turn`, `tool_use`, `max_tokens`,
  `stop_sequence`, `unusable`, or `other`; on openai_compat, `stop` is `end_turn`, `tool_calls`
  and `function_call` are `tool_use`, `length` is `max_tokens`, `content_filter` is `unusable`,
  and any other value or none is `other`. On anthropic the first four keep their names,
  `model_context_window_exceeded` is `max_tokens`, `pause_turn`, `refusal`, and
  `schema_enforcement_failed` are `unusable`, and any other value or none is `other`. An openai_compat reply that holds a tool call and would map to `end_turn`
  is `tool_use` (issue #1983), since an endpoint can answer a call under `stop`, as vLLM
  does for a named tool choice. Only `end_turn` is corrected: a reply cut at the token
  cap keeps `max_tokens` and an unknown reason keeps `other`, whatever they hold. So the
  assistant loop runs such a call (AI-LOOP-2), whatever tool choice the request sent;
  the closing call, which has no loop after it, does not (AI-LOOP-9). The anthropic
  provider maps the endpoint's own value and corrects nothing.
  Known gap, see #2221. \
  Enforced in: `services/ai-orchestrator/app/services/providers/anthropic_provider.py` (`_stop_reason_from_anthropic`); `services/ai-orchestrator/app/services/providers/openai_provider.py` (`_stop_reason_from_openai`, `_stop_reason_of_reply`) \
  Pinned by: `services/ai-orchestrator/tests/test_anthropic_provider.py` (`test_stop_reason_normalization`); `services/ai-orchestrator/tests/test_openai_provider.py` (`test_stop_reason_normalization`, `test_a_reply_holding_a_call_stops_on_tool_use_only_over_end_turn`, `test_a_reply_holding_no_call_keeps_the_mapped_reason`, `test_a_forced_call_over_the_wire`); `services/ai-orchestrator/tests/test_assistant_loop_ending_tool_call_route.py` (`test_calls_an_openai_reply_holds_under_stop_are_dispatched`); `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_a_call_the_mock_sends_under_stop_is_dispatched_on_openai_compat`)
- **AI-PROV-15.** The anthropic stream forwards only non-empty text deltas (a reasoning
  model's thinking is dropped) and ends with the same assembled response the buffered call
  would return. \
  Enforced in: `services/ai-orchestrator/app/services/providers/anthropic_provider.py` (`call_stream`) \
  Pinned by: `services/ai-orchestrator/tests/test_anthropic_provider.py` (`test_call_stream_drops_thinking_deltas`, `test_call_stream_skips_empty_text_deltas`, `test_call_stream_done_carries_tool_use_for_loop`)
- **AI-PROV-16.** The anthropic provider marks the system prompt as an ephemeral prompt
  cache block and reports cache read and write tokens separately from input tokens; the
  openai_compat provider reports zero for both. \
  Enforced in: `services/ai-orchestrator/app/services/providers/anthropic_provider.py` (`_system_to_anthropic`, `_response_from_anthropic`) \
  Pinned by: `services/ai-orchestrator/tests/test_anthropic_provider.py` (`test_call_sets_cache_control_on_system_block`, `test_response_from_anthropic_reads_cache_token_fields`, `test_response_from_anthropic_cache_fields_coerce_none_to_zero`)
- **AI-PROV-17.** On openai_compat each tool result becomes its own `role=tool` message,
  and an error result is prefixed with `[tool error] ` because the protocol has no error
  flag. \
  Enforced in: `services/ai-orchestrator/app/services/providers/openai_provider.py` (`_message_to_openai`, `_TOOL_ERROR_SENTINEL`) \
  Pinned by: `services/ai-orchestrator/tests/test_openai_provider.py` (`test_user_with_tool_results_emits_separate_tool_messages`, `test_tool_result_is_error_true_prepends_sentinel`)
- **AI-PROV-18.** Tool-call arguments that are not a JSON object are read as an empty object:
  on openai_compat a text that does not parse to one, on anthropic an input that is none (a text,
  a null, a list). The dispatcher then refuses the assistant's call as missing arguments, both
  write tools among them; `list_executions_for_reservation`, which needs none, runs without its
  filters. Of a streamed anthropic reply the SDK parses the arguments before HERD sees them: a
  broken text is read up to its break, or fails the turn. The reply says
  so beside the empty object (`input_fault` `unreadable`). On openai_compat it also says where
  an object of the arguments holds one key twice (`repeated_key`), of which the last value is
  read, and a response with no choices raises `AIError`. \
  Enforced in: `services/ai-orchestrator/app/services/providers/openai_provider.py` (`_safe_json_loads`, `_input_fault`, `_response_from_openai`); `services/ai-orchestrator/app/services/providers/anthropic_provider.py` (`_response_from_anthropic`) \
  Pinned by: `services/ai-orchestrator/tests/test_openai_provider.py` (`test_safe_json_loads_returns_empty_dict_on_malformed`, `test_safe_json_loads_returns_empty_on_non_dict`, `test_malformed_tool_arguments_surface_as_empty_input`, `test_a_number_python_cannot_read_is_malformed_and_its_reply_keeps_its_tokens`, `test_response_raises_on_empty_choices`, `test_a_fault_of_the_arguments_is_reported_beside_an_honest_call`, `test_of_two_faults_the_unreadable_one_is_reported`); `services/ai-orchestrator/tests/test_structured_reply.py` (`test_arguments_that_are_no_json_in_a_reply_that_ended_are_read_as_empty`, `test_the_assistants_call_without_readable_arguments_reaches_no_write`)
- **AI-PROV-19.** `ANTHROPIC_API_KEY` is never used as a credential; when it is set and
  `AI_API_KEY` is blank, one warning is logged at startup. \
  Enforced in: `services/ai-orchestrator/app/config.py` (`warn_if_anthropic_api_key_unused`) \
  Pinned by: `services/ai-orchestrator/tests/test_config.py` (`test_warns_when_anthropic_key_set_and_ai_api_key_blank`, `test_no_warning_when_ai_api_key_set`, `test_no_warning_when_anthropic_key_blank`)
- **AI-PROV-20.** The anthropic provider can be built with a blank key (a keyless local
  endpoint named by `AI_BASE_URL`); it hands the SDK the placeholder `EMPTY`. \
  Enforced in: `services/ai-orchestrator/app/services/providers/anthropic_provider.py` (`AnthropicProvider`) \
  Pinned by: `services/ai-orchestrator/tests/test_anthropic_provider.py` (`test_init_blank_key_hands_the_sdk_the_empty_placeholder`)
- **AI-PROV-21.** The seven structured calls (topology proposal, template identity,
  recipe draft, device plan, mapping of a table's columns, proposed device template, purpose
  classification) each offer one tool and make their requests in
  one place, `AIClient._structured_call`. The first request forces that tool (Anthropic
  `tool_choice` `{"type": "tool", "name": ...}`, OpenAI-compatible
  `{"type": "function", ...}`), the only request an endpoint that accepts it gets, and its reply is judged by
  AI-PROV-23. Anthropic documents that Claude Opus 5.5, Sonnet 5.5, Fable 5.1 and 5.2, and
  Mythos 5.1 and 5.2 refuse a forced choice with a 400 (the fallback is tested against
  the scripted AI mock, not a live model); when the endpoint refuses the forced request
  with the SDK's `BadRequestError` (HTTP 400) or `UnprocessableEntityError` (HTTP 422)
  of either provider (`PROVIDER_REFUSED_ERRORS`), the call asks again for the same tool
  under a tool choice of auto, the user message followed by a text block that tells the
  model to call the tool once (`STRUCTURED_CALL_INSTRUCTION`). A reply under auto
  holding no call of the tool (text, nothing, or a call of another name) gets exactly
  one retry that adds `STRUCTURED_CALL_REMINDER`, a text that names no earlier reply
  (the retry does not carry one), unless that reply stopped on `max_tokens` (OpenAI
  `length`): a retry would send the same `max_tokens`, so that reply is the last.
  The last reply is judged by AI-PROV-23 as any reply is, and a whole reply without the call ends in the
  route's existing 502 with its existing text and the answered requests' tokens. Any
  other failure of the forced request (another status, a timeout, an unreachable
  endpoint) raises as before; there are at most three requests. When the first auto
  request after a refused forced request is refused too (`PROVIDER_REFUSED_ERRORS`), the
  forced request's error is raised, so the route's log names the first cause; any other
  failure of an auto request, and a refusal of the retry, raises its own error. Once an
  auto request was answered after a refusal, the same client (one route request) starts
  its later structured calls under auto. The usage returned, or carried by the error,
  counts every answered request; a refused one reports none. The refusal and the retry
  are logged as `ai_structured_call_forced_choice_refused` (tool, error class, status)
  and `ai_structured_call_retry` (tool), never with provider text. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`_structured_call`, `_ask_for_the_call`, `PROVIDER_REFUSED_ERRORS`, `STRUCTURED_CALL_INSTRUCTION`, `STRUCTURED_CALL_REMINDER`, `propose_topology`, `suggest_template_identity`, `draft_recipe`, `draft_devices`, `map_columns`, `propose_template`, `classify_purpose`) \
  Pinned by: `services/ai-orchestrator/tests/test_structured_call.py` (`test_an_endpoint_that_accepts_a_forced_choice_gets_the_one_forced_request`, `test_a_forced_reply_without_the_call_is_not_retried`, `test_a_refused_forced_choice_is_asked_again_under_auto`, `test_an_auto_reply_without_the_call_gets_one_retry_with_the_reminder`, `test_any_auto_reply_without_a_call_of_the_tool_is_retried`, `test_two_auto_replies_without_the_call_end_in_the_existing_error`, `test_a_forced_request_failing_any_other_way_is_not_asked_again`, `test_the_refusal_classes_are_exactly_each_sdks_400_and_422`, `test_a_failing_auto_request_after_a_refusal_raises_with_the_answered_tokens`, `test_a_client_that_saw_a_refusal_answered_under_auto_asks_under_auto_next`, `test_a_refusal_whose_auto_request_also_failed_leaves_the_client_forced`, `test_the_refusal_and_the_retry_are_logged_by_name_without_provider_text`, `test_a_refused_auto_request_after_a_refusal_raises_the_forced_requests_error`, `test_an_auto_request_failing_any_other_way_raises_its_own_error`, `test_a_client_already_under_auto_raises_its_auto_refusal_as_itself`, `test_an_auto_reply_stopped_at_max_tokens_is_not_retried`, `test_every_other_stop_reason_gets_its_one_retry`, `test_a_retry_stopped_at_max_tokens_still_makes_three_requests_at_most`, `test_an_auto_reply_stopped_at_max_tokens_is_logged_by_name`, `test_a_retry_stopped_at_max_tokens_is_logged_by_name`, `test_a_reply_stopped_at_max_tokens_still_moves_the_client_to_auto`, `test_the_reminder_stands_alone`); `services/ai-orchestrator/tests/test_structured_call_route.py` (`test_a_model_that_accepts_a_forced_choice_gets_one_forced_request`, `test_a_model_that_refuses_a_forced_choice_answers_under_auto`, `test_a_text_answer_under_auto_is_retried_once`, `test_text_answers_under_auto_end_in_the_routes_existing_502`, `test_a_forced_reply_in_text_answers_the_same_502_as_before`, `test_an_auto_answer_cut_at_the_token_cap_gets_no_retry`); `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_a_refused_forced_choice_is_answered_under_auto_through_the_real_sdks`, `test_the_anthropic_sdk_raises_its_bad_request_class_with_the_documented_text`); `tests/integration/test_ai_generate_uploads.py` (`test_a_generate_on_a_model_that_refuses_a_forced_choice_gets_the_proposal`); `tests/integration/test_template_identity.py` (`test_template_identity_on_a_model_that_refuses_a_forced_choice`)

- **AI-PROV-22.** Every model request of the seven structured calls has two bounds of
  HERD's own (issue #2034); before it they passed no timeout, so the SDK's client timeout
  (1800 seconds on the anthropic provider) was the only one. The first is
  `AI_STRUCTURED_CALL_TIMEOUT_S` (300) per request, passed to the provider as `timeout_s`
  (AI-PROV-11). The second is one deadline over every structured request of one
  `AIClient`, which lives one route request: `AI_STRUCTURED_DEADLINE_S` (600) from the
  moment the client's first structured request is about to be sent, so a route's own work
  before it (a generate's inventory summary) is not counted. Each request is given the
  smaller of the per-request timeout and the time left, and also runs under
  `asyncio.timeout_at` of the deadline, so it ends by the deadline even with a provider
  that does not honor `timeout_s`; a request that would start at or after the deadline is
  not sent. Running out of either raises `AICallTimeoutError` (from the provider
  `AI call exceeded <N>s`, at the deadline `AI structured-call deadline of <N>s reached`),
  which is not a refusal of AI-PROV-21, so no further request follows it, and which the
  callers raise as they raise any provider failure: `POST /generate` answers
  AI-GEN-22's 504, suggest-identity 502 `AI suggestion failed` (AI-IDENT-3), recipe draft
  and refine 502 `AI recipe drafting failed` (AI-RECIPE-13), device plan draft, refine,
  and draft from a table, and a template's proposal, 502 `assistant_failed` (AI-PLAN-6), and both purpose routes 502
  `AI classification failed` (AI-PURPOSE-12). A request that ran out reports no tokens;
  what the route's earlier answered requests spent is metered as for any failure
  (AI-QUOTA-5). The assistant's calls are not structured calls and keep their own
  bounds (AI-TURN-4). The defaults assume a model server that writes about 30 output
  tokens a second, a speed not measured on any particular server; a slower server needs
  both values raised together, since each request gets the smaller of the per-request
  timeout and the time left (`docs/ENV_VARS.md` has the arithmetic). At process start
  ai-orchestrator logs one warning when `AI_STRUCTURED_DEADLINE_S` is below
  `AI_STRUCTURED_CALL_TIMEOUT_S` (the deadline is then the real per-request bound); the
  values are used as set. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`AIClient`, `_structured_request`, `_structured_call`, `STRUCTURED_DEADLINE_TEXT`); `services/ai-orchestrator/app/services/llm_provider.py` (`AICallTimeoutError`); `services/ai-orchestrator/app/config.py` (`Settings`, `warn_if_deadlines_below_their_request_bounds`); `services/ai-orchestrator/app/main.py` (`warn_if_deadlines_below_their_request_bounds`) \
  Pinned by: `services/ai-orchestrator/tests/test_structured_call_deadline.py` (`test_the_defaults_are_three_hundred_and_six_hundred_seconds`, `test_every_structured_request_is_given_the_per_request_timeout`, `test_the_client_reads_both_bounds_from_the_settings`, `test_a_request_is_given_no_more_than_the_time_left_of_the_deadline`, `test_a_stalled_provider_that_ignores_its_timeout_ends_at_the_deadline`, `test_a_stalled_provider_ends_at_the_per_request_timeout`, `test_no_request_is_sent_once_the_deadline_has_passed`, `test_the_deadline_starts_at_the_first_request_not_at_construction`, `test_a_provider_that_answers_within_both_bounds_is_unchanged`); `services/ai-orchestrator/tests/test_structured_call_deadline_route.py` (`test_a_stalled_model_ends_at_the_per_request_timeout`, `test_a_stalled_model_ends_at_the_deadline`, `test_generate_stops_its_repair_rounds_at_the_deadline`, `test_a_refusing_model_whose_retry_stalls_still_meters_the_first_auto_reply`); `services/ai-orchestrator/tests/test_anthropic_provider.py` (`test_call_stream_past_its_budget_between_events_raises_the_timeout_class`, `test_call_stream_whose_final_message_times_out_raises_the_timeout_class`); `services/ai-orchestrator/tests/test_config.py` (`test_the_defaults_warn_of_nothing`, `test_a_deadline_equal_to_its_request_bound_is_not_warned_of`, `test_a_structured_deadline_below_the_request_timeout_is_warned_of_once`, `test_both_warnings_fire_when_both_deadlines_are_low`, `test_the_startup_calls_the_deadline_check_at_module_level`); `services/ai-orchestrator/tests/test_structured_call.py` (`test_an_endpoint_that_accepts_a_forced_choice_gets_the_one_forced_request`); `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_an_answer_that_is_no_list_of_devices_makes_no_plan`)
- **AI-PROV-23.** A reply that is not whole is no answer, for every structured call. One
  function judges it, `whole_reply`, in the one place they all pass, `_structured_call`; no
  caller judges again what it refuses. \
  A reply that stopped at a limit (`max_tokens`, AI-PROV-14) raises `AIReplyCutError`, whatever
  it holds: nothing of it is read, as a call or as text, and neither a repair, a further attempt
  of a recipe, nor the classifier's retry follows it. \
  A reply its provider says is not to be used as it is (`unusable`) is no answer either. \
  A reply that stopped for a reason nobody has judged (`other`, which is also none at all) is
  read when the arguments of its call are a JSON object, since an endpoint may send words of its
  own; where they are not, it is no answer. \
  A reply with a second call, of the tool or of another beside it, is no answer. Only for
  recipe drafting, the identity suggestion, and purpose classification (`repeat_is_one`) are
  calls that are all equal taken as one: the same tool and the same JSON value (the order of
  keys does not count, `true` is not 1), with no `input_fault` and no more than 63 levels
  deep, where nobody can tell. Topology generation and the calls of the admin assistant refuse
  equal ones too, since a list of devices split into two equal halves would read as one of
  them (AI-PLAN-6). \
  These raise `AIReplyNotWholeError`. \
  Every other reply is handed to its caller as it came: a whole call, a call whose arguments were
  no JSON object in a reply that ended by itself (read as empty, AI-PROV-18), and a reply without
  the call, for which each caller has its own error. Nothing is stored of such an empty call:
  topology generation, the identity suggestion, and the calls of the admin assistant refuse it
  with the 502 of an answer that does not fit, the classifier asks once more (AI-PURPOSE-10), and
  for a recipe it is no draft (AI-RECIPE-9). The three calls of the admin assistant refuse more
  (AI-PLAN-6). \
  The tokens are booked as for any failed call. The refusal is logged as
  `ai_structured_call_stopped_at_max_tokens` or `ai_structured_call_reply_not_whole`, with the
  tool, the model, the tokens, and the stop reason, never with text of the reply. \
  Enforced in: `services/ai-orchestrator/app/services/structured_reply.py` (`whole_reply`); `services/ai-orchestrator/app/services/ai_client.py` (`_structured_call`); `services/ai-orchestrator/app/services/providers/anthropic_provider.py` (`_response_from_anthropic`) \
  Pinned by: `services/ai-orchestrator/tests/test_structured_reply.py` (`test_every_reason_of_each_sdk_has_its_row`, `test_a_reply_with_one_whole_call_by_why_it_stopped`, `test_nothing_of_a_cut_reply_is_read_whatever_it_holds`, `test_an_unknown_reason_over_arguments_that_end_in_the_middle_is_no_answer`, `test_an_unknown_reason_over_a_key_given_twice_is_read_as_any_such_call`, `test_arguments_that_are_no_json_in_a_reply_that_ended_are_read_as_empty`, `test_a_topology_in_text_is_read_unless_the_reply_is_refused`, `test_two_calls_are_one_only_when_their_inputs_are_the_same_value`, `test_an_unreadable_call_beside_an_empty_one_is_not_its_repeat`, `test_a_reply_without_a_doubt_is_handed_on_as_it_came`, `test_every_structured_call_of_the_client_is_in_the_table`, `test_nothing_reaches_the_model_past_the_judgment`, `test_a_call_that_goes_around_is_found`); `services/ai-orchestrator/tests/test_structured_call.py` (`test_a_reply_cut_at_the_token_limit_is_no_answer_whatever_it_holds`, `test_two_equal_calls_are_one_only_where_a_repeat_says_no_more`, `test_two_calls_that_differ_are_no_answer`, `test_a_refused_reply_to_the_retry_carries_the_tokens_of_both`); `services/ai-orchestrator/tests/test_structured_call_route.py` (`test_a_cut_call_is_one_request_one_sentence_and_nothing_stored`, `test_a_reply_withheld_or_with_two_answers_is_the_routes_502`, `test_a_model_that_repeats_its_call_is_answered`, `test_a_topology_split_into_two_equal_calls_is_not_answered_by_one_half`, `test_nothing_of_a_call_without_readable_arguments_is_stored`); `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_a_cut_call_through_the_real_sdks_is_no_answer`); `tests/integration/test_ai_cut_replies.py` (`test_a_topology_that_is_cut_is_not_answered`, `test_an_identity_that_is_cut_is_not_suggested`, `test_a_template_that_is_cut_is_not_proposed`)
- **AI-PROV-24.** A token count of a reply is a whole number at or above 0, or it is 0 (issue
  #2662). The SDKs hand over what an endpoint sent without checking it, so a count can be `null`, a
  text, or a fraction; a `null` was added to a running total after the model had answered, which
  was a `TypeError`. Both provider classes read each count through `reported_count`, for every call
  and for a streamed turn, so the reply is used as one of an endpoint that reports no usage is: when
  neither count is one, the estimate of AI-QUOTA-3 is booked for it. A count of the input or the output that is none is
  logged as `ai_usage_count_unreadable`, with the count's name and the type of what came, unless
  the reply reports no usage at all; a cache count is not, since it is null where nothing was cached. \
  A reply whose content the provider class cannot read is an `AIError` that carries the tokens the
  reply counts, so those of a structured call are booked (AI-QUOTA-5) and a classification's is
  `answer_unusable` (AI-PURPOSE-14); its text names the class of the error alone. One that counts none fails as any
  error of the provider does (AI-PROV-4): a gateway's page has the status of an answer too. \
  Enforced in: `services/ai-orchestrator/app/services/llm_provider.py` (`reported_count`, `reading_a_reply`, `Usage`); `services/ai-orchestrator/app/services/providers/anthropic_provider.py` (`_response_from_anthropic`); `services/ai-orchestrator/app/services/providers/openai_provider.py` (`_response_from_openai`) \
  Pinned by: `services/ai-orchestrator/tests/test_reported_token_counts.py` (`test_what_is_no_count_is_zero_and_said`, `test_a_count_and_an_endpoint_that_reports_none_are_not_logged`, `test_an_error_with_its_own_tokens_keeps_them`, `test_what_cannot_be_read_carries_what_it_cost_and_none_of_its_text`, `test_a_null_count_of_a_real_sdk_reply_is_zero`, `test_every_route_answers_a_reply_whose_counts_are_null`); `services/ai-orchestrator/tests/test_purpose_fault_boundary.py` (`test_a_reply_that_cannot_be_read_costs_an_attempt_when_it_cost_tokens`); `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_null_counts_through_the_real_sdks_are_zero`); `tests/integration/test_purpose_review_flow.py` (`test_a_reply_that_counts_no_tokens_is_still_a_classification`)

**Out of scope.** How the gateway routes `/api/ai` and how JWTs are issued
(`identity-and-access.md`). Model choice and backend setup are operator guidance
([AI_PROVIDERS.md](../AI_PROVIDERS.md)).

### 8.2 LLM-driven topology generation

**What it does.** In the topology editor a user describes a lab in plain words, optionally
attaches reference files, and gets back a proposal drawn as dashed ghost nodes: devices
from their own visible inventory, chosen so every drawn connection has a real cable path.

**Surfaces.** User interface `frontend/src/components/topology-editor/AIDialog.tsx`;
route `POST /generate` (multipart form, response `GenerateResponse` in
`services/ai-orchestrator/app/schemas/generate.py`). Device resolution is section 8.3.

**Rules.**

- **AI-GEN-1.** `POST /generate` takes a `prompt` form field of 1 to 20000 characters,
  optional `files`, and optional `start_time` and `end_time` form fields, the window to
  plan for (issue #1948); any signed-in user may call it, and no token answers 401. The
  two times are given together or not at all: one alone is 422
  `start_time and end_time must be given together`. Each is converted with
  `herd_common.timeutil.to_utc_instant` (a value with no offset is taken as UTC); a value
  with no UTC equivalent is 422 `<field> must fall between 0001-01-01T00:00:00Z and
  9999-12-31T23:59:59.999999Z once converted to UTC`, and an end not after the start,
  compared as instants, is 422 `end_time must be after start_time`. Then the window is
  judged as a reservation create judges it (RES-CREATE-4, RES-CREATE-19, RES-CREATE-5 in
  `reservations.md`), in that order, against now, with reservations' settings read from
  the same variables (`RESERVATION_START_GRACE_SECONDS`,
  `RESERVATION_MAX_START_AHEAD_SECONDS`, `RESERVATION_MAX_DURATION_SECONDS`) and the
  create's sentences as the 422 detail: a start more than the grace before now is
  `start_time is too far in the past (more than <grace>s before now)`, a start later than
  now plus the ahead bound is `start_time is too far in the future (more than <bound>
  after now)` (whole days in days, else seconds), and a window longer than the cap is
  `reservation duration exceeds the maximum of <cap>s`; exactly each bound passes, and 0
  disables the ahead bound and the cap. The comparisons are the ones reservations runs
  (`herd_common.reservation_window`), and `POST /commit` makes the same check
  (AI-COMMIT-2). A value that is not a date and time is FastAPI's
  422 validation list. Two empty values (`start_time=""` with `end_time=""`) read as no
  window, so the request takes the no-window path of AI-GEN-3; one empty value beside a
  time is a window given by halves. These checks run before the checks of AI-GEN-2, so
  a refused window reads no inventory and asks no availability. \
  Enforced in: `services/ai-orchestrator/app/routes/generate.py` (`generate`, `_request_window`, `WINDOW_HALF_GIVEN_DETAIL`); `services/ai-orchestrator/app/services/booking_window.py` (`booking_window`, `WINDOW_ORDER_DETAIL`); `services/common/herd_common/reservation_window.py` (`window_instant`, `check_start_bounds`, `check_duration`, `start_ahead_text`); `services/ai-orchestrator/app/config.py` (`Settings`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_requires_auth`, `test_generate_rejects_empty_prompt`, `test_generate_refuses_one_window_bound_alone`, `test_generate_refuses_an_end_not_after_the_start`, `test_generate_refuses_a_time_with_no_utc_equivalent`, `test_generate_refuses_a_window_time_that_is_not_a_time`, `test_generate_window_is_checked_before_the_provider_gate`, `test_generate_with_two_empty_times_takes_the_no_window_path`, `test_a_start_older_than_the_grace_is_refused_with_creates_sentence`, `test_a_start_past_the_ahead_bound_is_refused_with_creates_sentence`, `test_zero_disables_the_ahead_bound_and_the_duration_cap`, `test_a_window_longer_than_the_cap_is_refused_with_creates_sentence`, `test_the_window_checks_run_in_creates_order`, `test_generate_refuses_what_a_create_refuses_before_any_read`); `services/common/tests/test_reservation_window.py` (`test_the_past_grace_passes_at_the_bound_and_refuses_one_microsecond_older`, `test_the_ahead_bound_passes_at_the_bound_and_refuses_one_microsecond_later`, `test_the_duration_cap_passes_at_the_cap_and_refuses_one_microsecond_more`, `test_the_ahead_bound_is_named_in_whole_days_or_else_seconds`); `tests/integration/test_ai_generate_window.py` (`test_generate_refuses_a_window_longer_than_the_duration_cap`)
- **AI-GEN-2.** The route checks the provider (503), then the quota (429), then the uploads
  (400), and only then reads the inventory summary, so a refused request makes no inventory
  call. When inventory cannot answer the summary read (a transport error, a non-2xx, or a
  body that is not the expected JSON), the route answers 503
  `Could not read inventory; no topology was generated. Retry the request.`, with no
  upstream text. With a window the summary is AI-GEN-18's, read at the same point, with
  the same 503 for inventory and AI-GEN-19's for availability. \
  Enforced in: `services/ai-orchestrator/app/routes/generate.py` (`generate`, `_inventory_provider`, `_window_inventory_provider`); `services/ai-orchestrator/app/services/generator.py` (`INVENTORY_UNAVAILABLE_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_unconfigured_makes_no_inventory_call`, `test_generate_over_quota_makes_no_inventory_call`, `test_generate_rejected_upload_makes_no_inventory_call`, `test_generate_503_when_inventory_summary_fails`)
- **AI-GEN-3.** Without a window the summary is one `GET /templates?template_type=device&limit=500` plus one
  `GET /devices` per template counting `AVAILABLE` `dut_only` devices, all with the
  caller's JWT and a 15 second timeout, so a template the caller cannot see, or beyond the
  first 500, is never offered; a transport error, any non-2xx, or an unreadable body raises
  `InventoryUnavailableError`, which carries the operation, the exception class, and the
  status but never the upstream text. The template list is unreadable when `read_json_body`
  refuses it (not JSON, nested past the decoder's recursion limit, or not an object), when
  `items` is missing or not a list of objects with a UUID `id` and a string `name`, or
  when a `vendor` or `model` is neither a string nor null; the log carries the fixed
  reason (issue #2032). A template's count is the `/devices` answer's
  `total` only when that is a JSON integer at or above 0 (`is_page_total`, issue #1990);
  an absent one, a boolean, a string, a number with a fraction or an exponent, a
  negative number, or a body that is not a JSON object raises the same error (class
  `UpstreamBodyUnusable`, no status, logged at WARNING), never a count in the prompt. A
  request without a window makes exactly these calls, as before issue #1948, by
  decision (its open question 1): an API client that sends no window sees no change;
  the browser always sends one (AI-UI-21). The calls together have AI-GEN-21's
  deadline. \
  Enforced in: `services/ai-orchestrator/app/services/inventory_client.py` (`fetch_inventory_summary`, `TEMPLATES_PAGE_SIZE`, `InventoryUnavailableError`); `services/ai-orchestrator/app/routes/generate.py` (`generate`); `services/common/herd_common/upstream_body.py` (`read_json_body`, `is_page_total`) \
  Pinned by: `services/ai-orchestrator/tests/test_inventory_client.py` (`test_fetch_inventory_summary_aggregates_counts`, `test_fetch_inventory_summary_forwards_bearer_header`, `test_fetch_inventory_summary_raises_on_templates_5xx`, `test_fetch_inventory_summary_raises_on_devices_5xx`, `test_fetch_inventory_summary_non_json_body_is_inventory_unavailable`, `test_a_device_count_that_is_not_a_json_integer_at_or_above_zero_is_unavailable`, `test_a_device_count_at_or_above_zero_is_the_templates_count`); `services/ai-orchestrator/tests/test_inventory_client_window.py` (`test_without_a_window_the_requests_are_exactly_todays`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_without_a_window_makes_todays_reads_and_echoes_no_window`, `test_generate_503_when_a_device_count_is_not_a_count`); `services/ai-orchestrator/tests/test_peer_body_reads.py` (`test_an_unusable_inventory_list_is_inventory_unavailable`, `test_generate_answers_its_pinned_503`)
- **AI-GEN-4.** When no template has an available device, the route answers 409
  `No device templates with available devices that you can see. An administrator can add
  devices or give you access to a device group.` without calling the model; the text names
  no developer command and is true for every role, since the summary covers only what the
  caller can see (issue #1334). With a window, where available means free for the whole
  window (AI-GEN-18), the second sentence is `Try another window, or an administrator can
  add devices or give you access to a device group.` (issue #1948). \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`generate_topology`, `NO_AVAILABLE_TEMPLATES_DETAIL`, `NO_FREE_TEMPLATES_FOR_WINDOW_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_409_when_inventory_has_no_templates`, `test_generate_409_when_templates_have_no_available_devices`, `test_generate_with_a_window_whose_devices_are_all_booked_is_409_without_a_model_call`)
- **AI-GEN-5.** The model is asked to call one tool, `propose_topology` (forced, or
  under auto where the endpoint refuses a forced choice, AI-PROV-21), whose
  `template_name` is an enum of the sorted visible template names (zero-count templates
  included); the prompt lists each template with its available count and, when known, its
  vendor and model. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`build_topology_tool`, `propose_topology`, `SYSTEM_PROMPT_TEMPLATE`); `services/ai-orchestrator/app/services/inventory_client.py` (`to_prompt_block`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_propose_topology_forces_tool_choice`); `services/ai-orchestrator/tests/test_inventory_client.py` (`test_summary_prompt_block_sorted`, `test_summary_prompt_block_includes_vendor_model_when_known`)
- **AI-GEN-6.** A proposal carries `purpose`, `devices` (`role`, `template_name`,
  `topology_type` `PHYSICAL` or `CLOUD`, optional `config` limited to `vlan` 1 to 4094,
  `ip`, `hostname`, `description`), `edges` (`source_role`, `target_role`, `layer` L1, L2,
  or L3), optional `elements` (`role`, `element_type` one of `vlan_segment`, `subnet`,
  `external_cloud`, `patch_trunk`, `label`, `attrs` limited to `vlan_id`, `cidr`,
  `description`), and `notes`. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`build_topology_tool`); `services/ai-orchestrator/app/schemas/generate.py` (`GenerateResponse`, `ProposedElement`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_build_topology_tool_advertises_elements_with_four_value_enum`, `test_build_topology_tool_elements_attrs_allowlist`); `services/ai-orchestrator/tests/test_generate_schemas.py` (`test_proposed_element_unknown_element_type_is_a_validation_error`, `test_generate_response_elements_defaults_to_empty`)
- **AI-GEN-7.** A tool result that fails the response schema answers 502
  `AI returned a response that did not match the expected schema` at once, with no repair
  attempt. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`generate_topology`, `AI_SCHEMA_VIOLATION_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_schema_violation_never_leaks_offending_input`)
- **AI-GEN-8.** When the provider's last reply (AI-PROV-21) is whole (AI-PROV-23) and holds no
  `propose_topology` call, its first text block that parses as JSON is used; with none, the route answers
  502 `AI returned no usable response`. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`propose_topology`); `services/ai-orchestrator/app/services/generator.py` (`AI_NO_USABLE_RESPONSE_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_propose_topology_falls_back_to_text_json_block`, `test_propose_topology_raises_when_no_usable_content`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_surfaces_ai_error`); `services/ai-orchestrator/tests/test_structured_call.py` (`test_the_topology_text_fallback_reads_the_last_reply_after_the_retry`); `services/ai-orchestrator/tests/test_structured_reply.py` (`test_a_topology_in_text_is_read_unless_the_reply_is_refused`)
- **AI-GEN-9.** Any other exception from the model call answers 502 `AI call failed`; an
  unreachable provider answers 503 `AI provider is unreachable`. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`generate_topology`, `AI_CALL_FAILED_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_bare_exception_never_leaks_text`, `test_generate_503_on_provider_unreachable`)
- **AI-GEN-10.** Seven proposal mistakes are refused: a template not in the summary, more
  devices of a template than are available, a role name used twice across devices and
  elements, an edge naming an undefined role, an edge from a role to itself, an edge
  between two elements, and a second edge between the same two device roles in either
  direction. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`_validate_against_inventory`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_rejects_unknown_template`, `test_generate_rejects_overcommit`, `test_generate_rejects_duplicate_roles`, `test_generate_rejects_duplicate_role_across_device_and_element`, `test_generate_rejects_edge_with_unknown_role`, `test_generate_rejects_self_loop_edge`, `test_generate_rejects_element_to_element_edge`, `test_generate_rejects_duplicate_device_to_device_edge`)
- **AI-GEN-11.** Each such mistake re-prompts the model with the error and the exact list
  of allowed template names, up to `AI_GENERATE_MAX_REPAIRS` times (0 to 5, default 2;
  0 fails on the first mistake); after the last attempt the route answers 502 with the
  mistake's text. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`generate_topology`, `_repair_feedback`); `services/ai-orchestrator/app/config.py` (`Settings`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_repairs_unknown_template_on_retry`, `test_generate_repairs_self_loop_edge_on_retry`, `test_generate_repair_loop_caps_at_max_repair_attempts_for_element_error`, `test_generate_zero_max_repairs_disables_retry`)
- **AI-GEN-12.** A duplicate device-to-device edge is refused even though the canvas
  supports parallel cables, by decision (issue #827 and the comment in
  `_validate_against_inventory`: AI edges carry no port names, so a repeat is taken as a
  mistake); several devices attaching to one element are allowed. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`_validate_against_inventory`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_rejects_duplicate_device_to_device_edge`, `test_generate_allows_two_devices_attached_to_the_same_element`, `test_generate_allows_edge_from_device_role_to_element_role`)
- **AI-GEN-13.** A proposal without `elements` is valid and answers `elements: []`. \
  Enforced in: `services/ai-orchestrator/app/schemas/generate.py` (`GenerateResponse`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_device_only_proposal_defaults_elements_to_empty`)
- **AI-GEN-14.** Token usage is summed over every attempt of one request and recorded once:
  after a successful response, or, when the request fails, as the total the failed
  request's attempts reported (AI-QUOTA-5). \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`generate_topology`, `GeneratorError`); `services/ai-orchestrator/app/routes/generate.py` (`generate`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_records_usage_when_quota_enabled`, `test_generate_failed_after_repairs_meters_every_attempt`)
- **AI-GEN-15.** After resolution, the resolved devices' `topology_type` values must agree
  (a device record without one is not judged). A proposal that mixes types is a repairable
  mistake: the model is re-prompted with one line per type naming its templates, from the
  same `AI_GENERATE_MAX_REPAIRS` budget; after it, the route answers 422
  `{"error": "topology_mixed_types", "groups": [{topology_type, roles, templates}], "message"}`.
  A uniform proposal answers each device's `topology_type` as its resolved device's type.
  The committer still writes `topologyType: "PHYSICAL"` on every device node
  (AI-COMMIT-4). \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`_check_uniform_topology_type`, `TopologyMixedTypesError`, `_propose_until_valid`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_mixed_types_repairs_then_returns_structured_422`, `test_generate_mixed_types_is_repaired_on_retry`, `test_generate_topology_type_follows_the_resolved_devices`)
- **AI-GEN-16.** The response's `file_summaries` lists each extracted file's `filename`,
  character count, and `truncated` flag. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`generate_topology`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_forwards_file_context_to_ai`)
- **AI-GEN-17.** A proposal nested deeper than `JSON_OBJECT_MAX_DEPTH` (63) levels, the
  proposal itself level 1, whether the `propose_topology` call's input or the JSON of the
  text fallback of AI-GEN-8, is no usable answer: the route answers 502
  `AI returned no usable response` with no repair attempt, and the tokens the call
  reported are metered (AI-GEN-14). A text block nested past the JSON parser's own
  limit, about 10000 levels, is no candidate, like text that is not JSON (AI-GEN-8):
  the fallback reads on, and with no other candidate the route answers the same metered
  502. Before issue #1914 a proposal past about 255 levels was answered through the
  response model, whose serializer refuses a value nested past 255 levels, and the route
  answered 500 with nothing metered; a text block past the parser's limit answered 502
  `AI call failed` with nothing metered. A `propose_topology` call nested past the
  parser's limit never reaches this rule: the Anthropic SDK cannot read the response,
  a failed call with no usage read, answered 502 `AI returned no usable response` with
  nothing of that call metered, and the OpenAI-compatible provider reads the call's
  arguments as `{}` (AI-TOOL-14), which AI-GEN-7 answers. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`propose_topology`, `_bounded_proposal`) \
  Pinned by: `services/ai-orchestrator/tests/test_tool_input_depth.py` (`test_a_proposal_at_the_bound_is_returned`, `test_a_proposal_past_the_bound_is_no_usable_answer`, `test_a_text_proposal_past_the_bound_is_no_usable_answer`, `test_a_text_proposal_at_the_bound_is_returned`, `test_a_text_proposal_past_the_json_parser_is_no_usable_answer`, `test_the_text_fallback_reads_on_past_a_text_the_json_parser_cannot_read`, `test_an_anthropic_proposal_past_the_json_parser_is_a_failed_call`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_answers_502_for_a_proposal_nested_too_deep_and_meters_it`, `test_generate_answers_a_proposal_at_the_depth_bound`, `test_generate_answers_502_for_a_text_proposal_past_the_json_parser_and_meters_it`)
- **AI-GEN-18.** With a window (issue #1948), the summary makes AI-GEN-3's
  `GET /templates` call, then per template one
  `GET /devices?template_id=<id>&dut_only=true&limit=500` with the caller's JWT
  (`WINDOW_SCAN_LIMIT`: a known limit, a template with more devices is counted over its
  first 500 in inventory order, by the issue's default for open question 2). Of those it
  keeps the devices whose status now is `AVAILABLE` or `RESERVED`, or only `AVAILABLE`
  when the planner treats the window as starting now (`plans_as_start_now`): a start no
  more than `RESERVATION_START_GRACE_SECONDS` plus `START_NOW_REVIEW_MARGIN_SECONDS`
  (900, fifteen minutes) after now. The grace alone is the line RES-CREATE-11 in
  `reservations.md` draws for a booking that starts now, judged by the create with its
  own clock at the commit; the margin is the review time the planner allows between
  this read and the commit (issue #2018). A commit made within it after the read never
  finds a window the planner offered `RESERVED` devices for inside the grace, so it is
  never refused for the status of a device that was offered while `RESERVED`; a commit
  made later can be, and the commit then relays the create's 422 naming the devices
  (AI-COMMIT-11). A device that was `AVAILABLE` when offered can still be refused at any
  commit inside the grace, because another booking that starts meanwhile sets it
  `RESERVED`. The margin bounds the race for `RESERVED` devices and does not remove it:
  the planner cannot know when the user will commit. Its cost is the other way: a window starting between
  the grace and the grace plus the margin is offered only `AVAILABLE` devices, never a
  `RESERVED` one that a quick commit could have booked. A device that is `OFFLINE` or
  `MAINTENANCE` now, or has any other status, is never offered; a `status` that is neither
  a string nor null makes the answer unreadable like AI-GEN-3's (issue #2032). The count is how many of those reservations'
  `POST /availability` (RES-AVAIL-2) answers `free`, asked with the caller's JWT in
  requests of at most 200 ids (`AVAILABILITY_CHUNK`) carrying the window's two UTC
  instants and no `exclude_reservation_id`, so a device is counted only when a create
  for the whole window would not be refused for a time conflict (RES-CONFLICT-7). Each
  template line keeps its `- <name>: <n> available` shape, and one sentence before the
  lines says `Available means free for the whole requested window, <start> to <end>
  (UTC).` A template of 300 devices costs two availability requests, so fifty such
  templates cost at most 100. The read as a whole has AI-GEN-21's deadline. \
  Enforced in: `services/ai-orchestrator/app/services/inventory_client.py` (`fetch_inventory_summary_for_window`, `_free_devices_of_template`, `offered_for_window`, `plans_as_start_now`, `window_sentence`, `to_prompt_block`, `WINDOW_SCAN_LIMIT`, `WINDOW_STATUSES`, `START_NOW_STATUSES`, `START_NOW_REVIEW_MARGIN_SECONDS`); `services/ai-orchestrator/app/services/availability_client.py` (`free_device_ids`, `AVAILABILITY_CHUNK`); `services/ai-orchestrator/app/routes/generate.py` (`_window_inventory_provider`); `services/ai-orchestrator/app/config.py` (`Settings`) \
  Pinned by: `services/ai-orchestrator/tests/test_inventory_client_window.py` (`test_a_device_booked_over_the_whole_window_is_not_counted_and_not_drawn`, `test_a_booking_inside_or_across_one_edge_of_the_window_holds_the_device`, `test_bookings_that_only_touch_the_window_leave_the_device_free`, `test_the_status_now_decides_what_may_be_offered`, `test_the_start_now_line_is_the_grace_plus_the_review_margin`, `test_no_commit_within_the_margin_finds_an_offered_window_inside_the_grace`, `test_the_issues_sequence_no_longer_offers_the_reserved_device`, `test_availability_is_asked_in_chunks_of_200_over_at_most_500_devices`, `test_every_request_carries_the_callers_jwt_and_the_window_as_utc`, `test_fifty_templates_of_300_devices_make_at_most_100_availability_calls`, `test_a_windowed_block_says_what_available_means_and_keeps_each_line`, `test_each_availability_request_carries_the_15_second_timeout`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_with_a_window_counts_and_resolves_only_devices_free_for_it`, `test_generate_offers_a_reserved_device_only_past_the_review_margin`, `test_generate_with_a_window_whose_devices_are_all_booked_is_409_without_a_model_call`); `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_generate_route_with_a_window_still_gets_a_proposal_from_the_mock`); `infra/ai-mock/tests/test_ai_mock_scripts.py` (`test_topology_reads_a_summary_written_for_a_window`); `services/ai-orchestrator/tests/test_peer_body_reads.py` (`test_an_unusable_inventory_list_is_inventory_unavailable`)
- **AI-GEN-19.** Every `POST /availability` of AI-GEN-18 and AI-RESOLVE-16 fails closed:
  a transport error, a timeout, any non-2xx but a 400 or a 422 (a 401, 403, 404, 409, or
  429 included), a body that is not JSON, is nested too deep to parse, or is not an object
  (issue #2249), or a body that does not name every asked device exactly once, and no other, with a string `device_id` and a boolean `free`,
  answers 503 `Could not check device availability for the requested window; no topology
  was generated. Retry the request.`, with no upstream text. A 400 or a 422 says the
  request itself is wrong, which a retry cannot mend, so it answers 422 `Reservations
  refused the requested window; no topology was generated. Change the start or end
  time.` instead, with no upstream text. AI-GEN-1 has already refused every window a
  create refuses, so that 422 is reached only when reservations refuses a request
  ai-orchestrator took: the two services judge one window by different settings, or the
  body ai-orchestrator built fails reservations' request validation (a device id that is
  not a UUID, for one). A failure in any request of the read, a later chunk's included,
  fails the whole read; no count or candidate is taken from the chunks that answered. On the
  summary either answer comes before any model call; during resolution neither is
  repaired. Generation never falls back to the devices' status now. A read cut by a
  deadline (AI-GEN-21, AI-RESOLVE-17) answers the inventory 503 instead, whichever
  request was in flight. \
  Enforced in: `services/ai-orchestrator/app/services/availability_client.py` (`free_device_ids`, `_free_ids_from`, `AvailabilityUnavailableError`, `AvailabilityWindowRefusedError`, `REQUEST_REFUSED_STATUSES`); `services/ai-orchestrator/app/services/generator.py` (`AVAILABILITY_UNAVAILABLE_DETAIL`, `AVAILABILITY_WINDOW_REFUSED_DETAIL`, `_resolve_devices`); `services/ai-orchestrator/app/routes/generate.py` (`_window_inventory_provider`) \
  Pinned by: `services/ai-orchestrator/tests/test_inventory_client_window.py` (`test_every_unusable_availability_read_fails_closed`, `test_a_refusal_of_the_request_itself_is_its_own_error`, `test_a_failure_in_a_later_chunk_fails_the_whole_read`, `test_an_inventory_failure_with_a_window_is_still_inventory_unavailable`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_availability_failure_on_the_summary_is_503_before_any_model_call`, `test_generate_availability_failure_while_resolving_is_503_and_not_repaired`, `test_generate_availability_refusing_the_request_is_422_not_retry`, `test_generate_availability_refusing_the_request_while_resolving_is_422`); `services/ai-orchestrator/tests/test_single_peer_reads.py` (`test_an_unusable_availability_is_no_answer`, `test_generate_answers_the_availability_503`)
- **AI-GEN-20.** The response carries `window`: `{start_time, end_time}`, the request's
  two UTC instants, or null without a window, files attached or not. The generator sets
  it after the proposal validates. A model answer's own `window` and `file_summaries`
  keys, the two the generator sets itself, are dropped before the answer is validated,
  so neither a well-formed nor a malformed one (a string, a number, a time that is not a
  time) fails the proposal or reaches the response. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`generate_topology`, `_propose_until_valid`, `GENERATOR_OWNED_KEYS`); `services/ai-orchestrator/app/schemas/generate.py` (`GenerateResponse`, `GenerateWindow`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_with_a_window_echoes_the_request_never_the_models`, `test_generate_without_a_window_ignores_any_model_window`, `test_generate_ignores_a_model_file_summaries_key`, `test_generate_with_a_window_and_a_file_echoes_the_window`, `test_generate_without_a_window_makes_todays_reads_and_echoes_no_window`, `test_generate_with_a_window_counts_and_resolves_only_devices_free_for_it`)
- **AI-GEN-21.** The summary read, with a window (AI-GEN-18) or without (AI-GEN-3), has
  one deadline over all its requests, `SUMMARY_DEADLINE_SECONDS` (120), since each
  request's own 15 second timeout bounds that request only (issue #2016). It is sized
  from the read's own cap: the read takes at most 500 templates (`TEMPLATES_PAGE_SIZE`),
  each costing one `GET /devices` and, with a window, up to three `POST /availability`
  (500 devices scanned, 200 a request), so the read is at most 1 + 500 x 4 = 2,001
  requests with a window and 1 + 500 = 501 without, and 2,001 requests at 60
  milliseconds each take about 120 seconds. The nightly load run measures `GET
  /api/inventory/devices` at a p95 of 20 to 56 milliseconds (`tests/load/p95_budgets.json`),
  and the browser always sends a window. At 40 milliseconds a request the deadline
  admits all 500 templates with a window (80 seconds) and without (20 seconds); at 100
  milliseconds it admits all 500 without a window (50.1 seconds) and 299 with one (1,197
  requests); past that a larger inventory answers this 503. A read not finished by then
  is cancelled and raises `InventoryUnavailableError` (operation `summary`, class
  `TimeoutError`), so the route answers AI-GEN-2's 503 `Could not read inventory; no
  topology was generated. Retry the request.`, before any model call: no summary of
  the templates read so far is used. \
  Enforced in: `services/ai-orchestrator/app/services/inventory_client.py` (`SUMMARY_DEADLINE_SECONDS`, `fetch_inventory_summary`, `fetch_inventory_summary_for_window`) \
  Pinned by: `services/ai-orchestrator/tests/test_inventory_client_window.py` (`test_the_summary_deadline_is_one_hundred_twenty_seconds`, `test_a_summary_read_past_its_deadline_is_inventory_unavailable`, `test_a_summary_read_under_its_deadline_is_unchanged`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_summary_past_its_deadline_is_503_before_any_model_call`)
- **AI-GEN-22.** A model request of the generation that ran out of time (AI-PROV-22: past
  `AI_STRUCTURED_CALL_TIMEOUT_S`, or cut off or not sent at `AI_STRUCTURED_DEADLINE_S`)
  answers 504 `The AI model did not answer in time; no topology was generated. Retry the
  request.` at once, with no further attempt, and the tokens the earlier attempts reported
  are metered (AI-GEN-14). So every model request of one generate ends by
  `AI_STRUCTURED_DEADLINE_S` after the first was sent, whatever `AI_GENERATE_MAX_REPAIRS`
  allows; the reads before and between them keep their own deadlines (AI-GEN-21,
  AI-RESOLVE-7, AI-RESOLVE-17). \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`_propose_until_valid`, `AI_TIMED_OUT_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_structured_call_deadline_route.py` (`test_a_stalled_model_ends_at_the_per_request_timeout`, `test_a_stalled_model_ends_at_the_deadline`, `test_generate_stops_its_repair_rounds_at_the_deadline`)
- **AI-GEN-23.** An answer that stopped at a limit (AI-PROV-23) answers 502 `The AI's answer was
  too long and was cut off, so no topology was generated. Ask for a smaller topology.` at once,
  with no repair attempt. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`_propose_until_valid`, `AI_ANSWER_CUT_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_structured_call_route.py` (`test_a_cut_call_is_one_request_one_sentence_and_nothing_stored`, `test_the_sentences_are_the_ones_the_routes_answer`); `frontend/src/test/components/AIDialog.test.tsx` (`toasts the service's 502 sentence when the answer was cut off (issue #2634)`)
- **AI-UPLOAD-1.** More than `UPLOAD_MAX_FILES` (default 5) file parts answers 400
  `Too many files: ...` before any part is read. \
  Enforced in: `services/ai-orchestrator/app/routes/generate.py` (`_read_uploads`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_read_uploads_rejects_too_many_files_without_reading_any`); `tests/integration/test_ai_generate_uploads.py` (`test_files_past_the_count_cap_are_refused`)
- **AI-UPLOAD-2.** Each part is read in 64 KiB chunks; the read stops with 400 at the chunk
  that takes the part past `UPLOAD_MAX_FILE_BYTES` (default 5 MiB) or the request past
  that size times the file cap. \
  Enforced in: `services/ai-orchestrator/app/routes/generate.py` (`_read_uploads`, `_UPLOAD_READ_CHUNK_BYTES`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_read_uploads_aborts_streaming_read_past_the_per_file_cap`, `test_generate_rejects_oversized_upload`); `tests/integration/test_ai_generate_uploads.py` (`test_a_file_at_the_per_file_cap_is_read_and_one_byte_more_is_refused`)
- **AI-UPLOAD-3.** A part with no filename or no bytes is skipped silently. \
  Enforced in: `services/ai-orchestrator/app/routes/generate.py` (`_read_uploads`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_read_uploads_skips_nameless_and_empty_parts`)
- **AI-UPLOAD-4.** Only `.pdf`, `.txt`, `.md`, `.json`, `.xml`, `.tgz`, and `.tar.gz` are
  accepted; any other extension answers 400 naming the accepted list. \
  Enforced in: `services/ai-orchestrator/app/services/extractor.py` (`SUPPORTED_EXTENSIONS`, `_extract_one`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_rejects_unsupported_file_extension`); `services/ai-orchestrator/tests/test_extractor.py` (`test_extract_rejects_unsupported_extension`)
- **AI-UPLOAD-5.** PDF text comes from pdfplumber, read in a capped child process
  (AI-UPLOAD-19 to AI-UPLOAD-23; an unparsable PDF answers 400); JSON is pretty-printed
  with sorted keys, or passed raw when invalid (AI-UPLOAD-24); a tar.gz yields only its
  text members (`.txt`, `.md`, `.json`, `.xml`, `.log`, `.cfg`, `.conf`, `.yaml`, `.yml`)
  no larger than the per-file cap; text decodes as UTF-8 with a Latin-1 fallback. \
  Enforced in: `services/ai-orchestrator/app/services/extractor.py` (`_extract_pdf`, `_extract_json`, `_extract_tgz`, `_extract_one`); `services/ai-orchestrator/app/services/_tgz_child.py` (`read_tgz_text`, `TEXT_EXTENSIONS`, `decode_text`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor.py` (`test_extract_json_reformats_valid_json`, `test_extract_json_falls_back_to_raw_on_invalid`, `test_extract_tgz_pulls_text_members`, `test_extract_pdf_raises_for_garbage`); `services/ai-orchestrator/tests/test_extractor_branches.py` (`test_tgz_skips_oversized_member`, `test_decode_text_falls_back_to_latin1`)
- **AI-UPLOAD-6.** All files together yield at most `UPLOAD_MAX_EXTRACTED_CHARS` (default
  80000) characters; a file that is cut, or reached after the budget is spent, is marked
  `truncated`. A tgz is cut only at the budget, by characters (AI-UPLOAD-9, issue #1648). \
  Enforced in: `services/ai-orchestrator/app/services/extractor.py` (`extract_files`); `services/ai-orchestrator/app/services/_tgz_child.py` (`read_tgz_text`, `_read_member`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor.py` (`test_extract_truncates_when_over_char_budget`, `test_extract_second_file_marked_truncated_when_budget_exhausted`); `services/ai-orchestrator/tests/test_extractor_tgz_budget.py` (`test_the_text_is_cut_only_at_the_character_budget`, `test_a_member_that_ends_exactly_at_the_budget_is_not_truncated`, `test_a_text_member_after_an_exact_fit_marks_the_file_truncated`, `test_a_wide_member_cut_by_the_default_budget_is_marked_truncated`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_tgz_member_of_wide_characters_cut_by_the_budget_is_truncated`); `tests/integration/test_ai_generate_uploads.py` (`test_a_tgz_of_wide_characters_is_cut_at_the_character_budget`)
- **AI-UPLOAD-7.** Extracted text goes to the model ahead of the prompt, framed as
  untrusted context; with no files the prompt is sent alone. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`propose_topology`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_propose_topology_prepends_file_context_when_present`, `test_propose_topology_omits_file_context_wrapper_when_absent`); `tests/integration/test_ai_generate_uploads.py` (`test_an_honest_pdf_is_read_in_the_container_and_reaches_the_provider`, `test_an_honest_tgz_and_a_text_file_are_read_and_reach_the_provider`)
- **AI-UPLOAD-8.** A tgz is opened through `herd_common.bounded_tar.open_bounded_tar`
  with `_BoundedTarInfo`, a subclass of the shared `BoundedTarInfo` (the driver readers'
  rules are CFG-LOAD-3 in `device-configuration.md` and INV-DRV-7 in `inventory.md`). A
  pax extended header or a GNU long name or long link whose record, rounded up to the
  512-byte block, is over `MAX_TAR_READ_BYTES` (1 MiB) is refused at its header block,
  before any of the record is read into memory, and no single read from the decompressed
  stream may exceed that bound; the request fails as a whole (issues #1192 and #1279).
  Since issue #1201 the header ceilings of AI-UPLOAD-15, both under this bound, refuse
  such a header first with their own detail, so no upload reaches this bound's refusal,
  400 `The tgz archive has a tar header record over 1048576 bytes (a pax extended header
  or GNU long name); nothing was extracted`; it stays as the second line, pinned with
  those ceilings raised past it. \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`read_tgz_text`, `TGZ_READ_LIMIT_DETAIL`); `services/common/herd_common/bounded_tar.py` (`open_bounded_tar`, `BoundedTarInfo`, `EXTENDED_HEADER_TYPES`, `BoundedTarStream`, `MAX_TAR_READ_BYTES`, `TarReadLimitError`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_branches.py` (`test_tgz_header_record_over_the_read_bound_is_refused_before_it_is_read`, `test_tgz_well_formed_pax_header_just_over_the_read_bound_is_refused`, `test_tgz_pax_header_just_under_the_read_bound_extracts`, `test_tgz_long_member_names_still_extract`, `test_tgz_read_refusal_and_member_chunk_follow_the_shared_bound`); `services/ai-orchestrator/tests/test_extractor_tgz_child.py` (`test_the_read_bound_refusal_comes_back_from_the_child`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_tgz_with_an_oversized_tar_header_answers_400`)
- **AI-UPLOAD-9.** A text member's data is read in chunks of `_MEMBER_READ_CHUNK_BYTES`
  (64 KiB), never in one call, because one read of a member is one read of up to that
  size from the bounded stream: a member larger than `MAX_TAR_READ_BYTES`, up to the per-file
  cap, extracts whole. The budget counts characters, so a member is read by characters
  (issue #1648): each chunk goes through an incremental UTF-8 decoder, and the read stops
  once the member's text reaches one character past the budget left after its separator
  and header, or at the member's end; when the separator and header alone pass the budget,
  none of the member's data is read. The budget is spent on the file's text so far,
  separators and headers included, and the walk ends at the next text member once that
  text is longer than the budget (AI-UPLOAD-11). So a file's text is cut only at the
  budget: either it holds every text member whole and is not truncated, or it holds
  exactly the budget's characters and is truncated (AI-UPLOAD-6). No member is cut while
  budget remains and none follows a cut one; a member that ends exactly at the budget is
  whole, and the file is truncated only when another text member the walk reads (one with
  data no larger than the per-file cap) follows it. While it decodes, the read holds the
  text it keeps, at most one character past the budget, and the chunk it is decoding, not
  the bytes it has decoded; a Latin-1 fallback rebuilds those bytes from the text
  (AI-UPLOAD-18). With the default `UPLOAD_MAX_EXTRACTED_CHARS` a member's text is at most
  80,001 characters. Before issue #1648 a member was read to the budget left plus 1024
  bytes, so a member of multi-byte characters came back shorter than the budget left, the
  file was not marked truncated, and the next member followed the cut one. \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`_read_member`, `_MEMBER_READ_CHUNK_BYTES`, `read_tgz_text`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_branches.py` (`test_tgz_member_larger_than_the_read_bound_extracts_whole`, `test_tgz_member_larger_than_the_budget_is_read_one_character_past_it`, `test_tgz_second_member_is_cut_by_what_the_first_member_used`, `test_tgz_small_archive_extracts_the_same_text_as_before`, `test_tgz_stops_at_budget`, `test_tgz_read_refusal_and_member_chunk_follow_the_shared_bound`); `services/ai-orchestrator/tests/test_extractor_tgz_budget.py` (`test_the_text_is_cut_only_at_the_character_budget`, `test_a_member_that_ends_exactly_at_the_budget_is_not_truncated`, `test_a_text_member_after_an_exact_fit_marks_the_file_truncated`, `test_the_walk_keeps_one_character_past_the_budget_after_several_members`, `test_a_chunk_boundary_at_every_byte_of_a_character_reads_the_same_text`, `test_a_member_cut_by_the_budget_is_read_in_memory_bounded_by_the_budget`)
- **AI-UPLOAD-10.** A tgz that cannot be read answers 400 `Failed to read tgz archive
  (<ExceptionClass>)`, the class name only. Every failure of the gzip layer (a body that
  is not gzip, a stream that ends early, corrupt compressed data, a wrong checksum met
  when the reader reaches the gzip trailer), whether it comes at the open, at a header,
  inside a member's data, or while a member is skipped, is raised as `tarfile.ReadError`,
  so the class named is `ReadError`. A run of consecutive pax extended or global headers,
  or GNU long names or long links, long enough that tarfile's reading of them recurses
  past the interpreter's limit (it calls itself once per such header; a few hundred with
  the default limit) raises `RecursionError`, which is not a tar error; it is caught by
  name and answers the same 400 naming its own class, `Failed to read tgz archive
  (RecursionError)`, whether the run opens the archive or follows a member. A shorter run
  extracts. Only those failures and the walk's own refusals become this 400: any other
  exception raised during the walk, a `MemoryError` or a programming error such as a
  `KeyError`, propagates out of `read_tgz_text` unchanged (issue #1201). Since the walk
  runs in the capped child (AI-UPLOAD-26), the child reports such an exception as
  `failed`, never its text, and the request answers the tgz reader failure 500; a
  `MemoryError` there is the memory limit's 400 (AI-UPLOAD-27). A tgz whose gzip stream is whole but
  whose tar has an invalid or cut header where a member's own header should be is not
  refused: tarfile reads such a header as the end of the archive, so the members before it
  extract and the request answers 200; the same header first is the 400 above. A bad or
  cut header that FOLLOWS a pax extended, global, or GNU long-name header is instead the
  400 `ReadError`, because tarfile is waiting for the described member's header and raises.
  A non-integer or over-long `GNU.sparse.realsize` is refused by AI-UPLOAD-16, not a 500. \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`read_tgz_text`, `_GZIP_FAILURES`, `TgzUnreadable`, `unreadable_detail`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor.py` (`test_extract_tgz_invalid_archive_raises`); `services/ai-orchestrator/tests/test_extractor_branches.py` (`test_tgz_gzip_layer_failure_is_an_extraction_error`, `test_tgz_honest_stored_block_stream_extracts`, `test_tgz_run_of_consecutive_headers_that_recurses_is_an_extraction_error`, `test_tgz_run_of_consecutive_headers_under_the_recursion_limit_extracts`, `test_tgz_walk_lets_an_error_it_does_not_name_propagate`, `test_tgz_bad_header_after_the_first_member_yields_the_members_before_it`, `test_tgz_bad_header_after_an_extended_header_is_an_unreadable_archive`); `services/ai-orchestrator/tests/test_extractor_tgz_child.py` (`test_the_recursion_refusal_comes_back_from_the_child`, `test_an_error_the_walk_does_not_name_is_the_reader_failure_and_logs_no_text`, `test_a_memory_error_in_the_walk_is_the_memory_refusal`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_tgz_of_consecutive_headers_that_recurse_answers_400`)
- **AI-UPLOAD-11.** A tgz holds at most `MAX_TGZ_ENTRIES` (10,000) members, a fixed
  ceiling with no setting. Every member the walk meets counts, whatever its type or
  extension, read or passed over. The member after the ten thousandth answers 400 `The tgz
  archive has more than 10000 entries; nothing was extracted` and no header after that
  member's is read, so the number of members the walk meets is bounded (what the reader
  holds for each is AI-UPLOAD-17); the request fails as a whole and no text is kept. An
  archive of exactly 10,000 members extracts. The character budget (AI-UPLOAD-6) ends the
  walk only at the next text member with data no larger than the per-file cap, so the
  members before that one still count and the members after it are never reached
  (issue #1195). \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`read_tgz_text`, `MAX_TGZ_ENTRIES`, `TGZ_ENTRY_LIMIT_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_branches.py` (`test_tgz_with_exactly_the_entry_ceiling_extracts`, `test_tgz_one_entry_over_the_ceiling_is_refused`, `test_tgz_one_entry_over_the_ceiling_is_refused_whatever_the_members_are`, `test_tgz_entry_flood_is_refused_at_the_member_past_the_ceiling`, `test_tgz_walk_ends_at_a_text_member_after_the_budget_and_not_before`, `test_tgz_ceilings_and_their_refusals_are_the_pinned_values`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_tgz_over_the_entry_ceiling_answers_400`); `tests/integration/test_ai_generate_uploads.py` (`test_a_tgz_past_the_entry_ceiling_is_refused`)
- **AI-UPLOAD-12.** The reader never moves a tgz's decompressed stream past
  `MAX_TGZ_DECOMPRESSED_BYTES` (104,857,600, a fixed ceiling with no setting). The bound is
  on the stream position, so it covers every kind of record: member data that is read,
  the data of a member that is passed over (which tarfile decompresses and discards), pax
  extended headers and GNU long names (read inside tarfile, counted by no sum of member
  sizes), padding, and a size a header declares with no data behind it. A read or a skip
  that would end past the ceiling answers 400 `The tgz archive extends past 104857600
  bytes uncompressed; nothing was extracted` before the stream moves, so the bytes past
  the ceiling are never read by the tar reader (the gzip layer decompresses ahead of the
  position into its own read buffer of `io.DEFAULT_BUFFER_SIZE`, 8 KiB on the Python 3.12 the
  images run and 128 KiB on 3.14, measured); the request fails as a whole and no
  text is kept.
  The bound is exact to the byte on the position and so to the 512-byte block on an
  archive: one whose first end-of-archive block ends at the ceiling extracts, one block
  more is refused (issue #1195). \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`_CeilingStream`, `read_tgz_text`, `MAX_TGZ_DECOMPRESSED_BYTES`, `TGZ_BYTES_LIMIT_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_branches.py` (`test_ceiling_stream_refuses_a_read_or_seek_past_the_ceiling_before_moving`, `test_tgz_no_record_type_moves_the_stream_past_the_byte_ceiling`, `test_tgz_records_under_a_small_ceiling_still_extract`, `test_tgz_whose_first_end_block_ends_at_the_byte_ceiling_extracts`, `test_tgz_one_block_past_the_byte_ceiling_is_refused`, `test_tgz_member_ending_past_the_byte_ceiling_is_refused_before_it_is_decompressed`, `test_tgz_flood_of_pax_headers_is_refused_at_the_byte_ceiling`, `test_tgz_ceilings_and_their_refusals_are_the_pinned_values`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_tgz_past_the_byte_ceiling_answers_400`)
- **AI-UPLOAD-13.** No extraction runs on the service's event loop, so other requests are
  served while it runs: a PDF (AI-UPLOAD-19) and a tgz or tar.gz (AI-UPLOAD-26) are each
  read in a child process, and every other type (the JSON print, the text decode) in a
  worker thread. An extraction refusal raised in the thread is the same 400 with the same
  detail (issue #1195). \
  Enforced in: `services/ai-orchestrator/app/routes/generate.py` (`_read_uploads`); `services/ai-orchestrator/app/services/extractor.py` (`extract_files`, `_extract_in_thread`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_read_uploads_runs_the_extraction_off_the_event_loop`, `test_read_uploads_maps_an_extraction_error_from_the_worker_thread_to_400`)
- **AI-UPLOAD-14.** A tgz member's name enters the extracted text with U+FFFD in place of
  each byte that is not valid UTF-8, whether the name is in the member's header or in a
  pax path record, so the text can always be encoded as UTF-8 and sent to the provider. A
  name that is valid UTF-8, non-ASCII included, is unchanged (issue #1196). \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`_safe_member_name`, `read_tgz_text`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_branches.py` (`test_tgz_member_name_that_is_not_utf8_enters_the_text_with_replacement_characters`, `test_tgz_honest_non_ascii_member_name_is_unchanged`, `test_safe_member_name_replaces_every_lone_surrogate_and_nothing_else`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_tgz_member_name_that_is_not_utf8_reaches_the_provider`)
- **AI-UPLOAD-15.** The extended headers in front of one tgz member (pax extended headers,
  Solaris `X` headers, and GNU long names and long links) may take at most
  `MAX_TGZ_MEMBER_HEADER_BYTES` (65,536) bytes together, counted from the header after the
  last member, and the pax global headers of the whole archive at most
  `MAX_TGZ_GLOBAL_HEADER_BYTES` (4,096) bytes together; both are fixed ceilings with no
  setting. Each header counts `self._block(self.size)`, its declared size rounded up to
  the 512-byte block, because tarfile reads the whole block and parses pax records until
  the block ends or a NUL, so a header declaring one byte can carry 511 more bytes of
  records. They are counted together because tarfile holds every header of a run until
  the member is reached, and keeps the global headers' records for the rest of the walk,
  copying them into every member. The header that passes a ceiling is refused once its
  512-byte descriptor block is read and before its data block is: 400 `The tgz archive has
  more than 65536 bytes of pax extended headers and GNU long names in front of one member;
  nothing was extracted` or `The tgz archive has more than 4096 bytes of pax global
  headers; nothing was extracted`; the request fails as a whole and no text is kept. An
  archive at either ceiling exactly extracts, as do `git archive` output (one 52-byte
  global comment), tarfile's PAX archives with long UTF-8 paths, and its GNU archives of
  10,000 members with long names (issue #1201). \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`_BoundedTarInfo`, `MAX_TGZ_MEMBER_HEADER_BYTES`, `MAX_TGZ_GLOBAL_HEADER_BYTES`, `TGZ_MEMBER_HEADER_LIMIT_DETAIL`, `TGZ_GLOBAL_HEADER_LIMIT_DETAIL`, `read_tgz_text`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_branches.py` (`test_tgz_header_ceilings_and_their_refusals_are_the_pinned_values`, `test_tgz_extended_header_over_its_ceiling_is_refused_before_it_is_read`, `test_tgz_extended_header_at_its_ceiling_extracts`, `test_tgz_run_of_extended_headers_is_counted_together`, `test_tgz_extended_header_count_starts_again_at_each_member`, `test_tgz_global_header_over_its_ceiling_is_refused_before_it_is_read`, `test_tgz_global_headers_are_counted_across_the_archive`, `test_tgz_padded_global_headers_are_counted_by_their_block`, `test_tgz_padded_member_headers_are_counted_by_their_block`, `test_tgz_run_of_small_headers_reaches_the_ceiling_before_tarfile_recurses`, `test_tgz_from_git_archive_extracts_the_same_text_as_without_its_global_header`, `test_tgz_pax_archive_with_long_utf8_paths_extracts`, `test_tgz_gnu_archive_of_the_entry_ceiling_with_long_names_extracts`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_tgz_past_a_header_ceiling_answers_400`, `test_generate_tgz_from_git_archive_reaches_the_provider`, `test_generate_tgz_with_an_oversized_tar_header_answers_400`)
- **AI-UPLOAD-16.** A tgz holding a sparse member in any GNU format (the type `S` member
  with its extension blocks, or a pax header naming sparse format 0.0, 0.1, or 1.0)
  answers 400 `The tgz archive has a sparse member, which is not supported; nothing was
  extracted`, wherever the member is; the request fails as a whole and no text is kept.
  A type `S` member is refused before its first extension block is read, and a pax
  sparse member once its pax header and its own header are read, before any of its
  data, where the 1.0 map is. Any other `GNU.sparse.` record in an extended or global
  header, which GNU tar writes only for sparse members, is refused in `_apply_pax_info`
  before tarfile converts it, so a non-integer or over-4,300-digit `GNU.sparse.realsize`
  that tarfile would turn into memory with a bare `int()` is this 400, not a 500
  (issue #1201). \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`_BoundedTarInfo`, `TGZ_SPARSE_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_branches.py` (`test_tgz_sparse_member_is_refused_before_its_map_is_read`, `test_tgz_sparse_member_is_refused_wherever_it_is`, `test_tarfile_still_has_the_methods_the_bounded_tarinfo_overrides`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_tgz_past_a_header_ceiling_answers_400`, `test_generate_tgz_with_a_bad_sparse_realsize_answers_400`)
- **AI-UPLOAD-17.** The memory the tgz reader holds is bounded by constants independent of
  the archive's content: with AI-UPLOAD-8, AI-UPLOAD-11, AI-UPLOAD-12, AI-UPLOAD-15, and
  AI-UPLOAD-16 in place, the walk empties `TarFile.members` after each step, so it holds
  one member at a time. The pax records it parses for that member come from at most
  `MAX_TGZ_MEMBER_HEADER_BYTES` of extended header blocks in front of it and
  `MAX_TGZ_GLOBAL_HEADER_BYTES` of global header blocks in the archive (AI-UPLOAD-15
  counts the block-rounded bytes tarfile actually reads, so a header declaring one byte
  cannot smuggle a block of records past the ceiling); besides them the walk keeps the
  text extracted so far, which the character budget bounds. In a child process capped at
  256 MiB of address space, a global header of just under 1 MiB in front of 1,000
  members, a sparse 1.0 map of ten million numbers, and 4,096 global headers each
  declaring one byte but carrying a full block (the issue's 1.7 GiB shape) are each
  refused in under two seconds (milliseconds measured), and 150 members each behind a
  full 64 KiB pax header extract, each raising the resident peak by under 16 MiB. These
  are the code's bounds; since issue #1409 the walk runs in a child whose address space,
  CPU time, and wall time the kernel caps behind them (AI-UPLOAD-26). The checks sit in overrides of private tarfile methods
  (`_proc_member`, `_proc_gnusparse_00`, `_01`, `_10`), so a test fails if a Python upgrade
  renames them or changes how tarfile calls them (issue #1201). \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`read_tgz_text`, `_BoundedTarInfo`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_branches.py` (`test_tgz_walk_holds_one_member_at_a_time`, `test_tarfile_still_has_the_methods_the_bounded_tarinfo_overrides`, `test_tgz_global_header_copied_into_a_thousand_members_is_refused_in_bounded_memory`, `test_tgz_sparse_map_of_ten_million_numbers_is_refused_in_bounded_memory`, `test_tgz_padded_global_header_flood_is_refused_in_bounded_memory`, `test_tgz_members_each_behind_a_full_extended_header_walk_in_bounded_memory`)
- **AI-UPLOAD-18.** A text member decodes as UTF-8 with a Latin-1 fallback (AI-UPLOAD-5),
  judged on the bytes its read took (AI-UPLOAD-9): a sequence that is not UTF-8 anywhere in
  them, in the first chunk or a later one, makes the whole member Latin-1, one character a
  byte, and its text is then the member's first bytes up to the budget, read on past the
  chunks already decoded when the budget needs more. A member read to its end therefore
  decodes as a whole member does, so one ending inside a character is Latin-1 throughout.
  A read that stops before the member's end can stop inside a character, at the end of
  the chunk it decoded last; the decoder holds those bytes back, and they are dropped only
  when they can begin a UTF-8 character. A tail that can never (a lead byte whose next byte
  is out of range, such as a CESU-8 surrogate, which the decoder buffers instead of
  raising) makes the member Latin-1 (issue #1201; before, a cut inside a character made the
  whole member Latin-1). Bytes past the last chunk read are never seen: when the bytes
  read are UTF-8 up to a held-back tail that can begin a character, the member stays
  UTF-8 even where the member read whole would be Latin-1 (an invalid byte past the last
  chunk read, or a held lead byte whose continuation there is invalid); the cut and the
  `truncated` flag are exact either way (issue #1648). \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`_read_member`, `_latin1_prefix`, `_starts_a_character`, `read_tgz_text`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_branches.py` (`test_tgz_member_cut_inside_a_utf8_character_decodes_as_utf8`, `test_tgz_member_cut_at_every_byte_of_a_character_keeps_the_whole_characters`, `test_tgz_cut_member_that_is_not_utf8_still_falls_back_to_latin1`, `test_tgz_cut_ending_in_a_cesu8_surrogate_falls_back_to_latin1`, `test_tgz_whole_member_ending_inside_a_character_is_read_as_latin1`, `test_tgz_three_megabyte_utf8_text_member_extracts_whole`); `services/ai-orchestrator/tests/test_extractor_tgz_budget.py` (`test_an_invalid_byte_in_a_later_chunk_makes_the_whole_member_latin1`, `test_a_member_found_not_utf8_is_read_on_to_the_budget_as_latin1`, `test_an_invalid_byte_in_the_last_chunk_read_makes_the_member_latin1`, `test_an_invalid_byte_past_the_last_chunk_read_leaves_the_text_utf8`, `test_a_held_lead_byte_at_the_end_of_the_last_chunk_read_leaves_the_text_utf8`)

- **AI-UPLOAD-19.** Every PDF is read in a child process, never in the service process
  (issue #1202). The child is `sys.executable -I -B _pdf_child.py` (isolated mode and no
  bytecode, as the execution sandbox starts its child, issue #1180), started with an empty
  environment, working directory `/`, no descriptor but its three pipes, and in a new
  session, so it leads its own process group. Before it reads the upload from stdin or
  imports pdfplumber or pdfminer it sets on itself, soft and hard: `RLIMIT_AS`
  `PDF_ADDRESS_SPACE_BYTES` (512 MiB), `RLIMIT_CPU` `PDF_CPU_SECONDS` (20; the hard
  limit is 21), `RLIMIT_FSIZE` 0, `RLIMIT_NOFILE` `PDF_NOFILE` (32), and `RLIMIT_CORE` 0,
  and reads each back. A limit that cannot be set, or reads back different, ends the child
  before the upload is read and the request answers 500 `The PDF reader failed; nothing
  was extracted`: the read fails closed, never runs without limits. The kernel enforces
  the limits, so they hold on every code path of the parser, including ones no test
  names; the tests below exercise 23 hostile shapes. The ceilings are fixed constants, not
  settings, chosen from measurement: Python with pdfplumber imported maps 47 MiB; 60 real
  PDFs of 100 KB to 28 MB read to the default character budget peaked at 202 MiB VmPeak
  and 187 MiB VmHWM (125 MiB VmPeak under the 5 MiB upload cap), so the address space is
  2.5 times the largest honest peak; the slowest honest read under the upload cap took
  5.05 CPU seconds, so the CPU limit is four times that. \
  Enforced in: `services/ai-orchestrator/app/services/_pdf_child.py` (`apply_limits`, `main`); `services/ai-orchestrator/app/services/capped_child.py` (`run_capped_child`); `services/ai-orchestrator/app/services/extractor.py` (`_extract_pdf`, `PDF_ADDRESS_SPACE_BYTES`, `PDF_CPU_SECONDS`, `PDF_NOFILE`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_pdf.py` (`test_the_child_applies_every_limit_before_the_parser_or_the_upload`, `test_a_child_that_cannot_apply_its_limits_reads_nothing`, `test_the_child_leads_its_own_group_with_an_empty_environment_and_three_descriptors`, `test_hostile_pdf_ends_inside_the_limits`, `test_truetype_cmap_loop_ends_at_the_shipped_cpu_limit`, `test_the_shipped_cpu_and_wall_limits_are_the_pinned_values`)
- **AI-UPLOAD-20.** The service process bounds what it spends on the child, whatever the
  child does (issue #1202). It keeps at most `4 * (budget + 1)` bytes of the child's
  stdout (an honest child writes at most `budget + 1` characters of UTF-8) and at most
  `MAX_STDERR_BYTES` (64 KiB) of its stderr, and kills the child at the first byte past
  either, which answers the reader failure 500. It kills the child at `PDF_WALL_SECONDS`
  (30) from its start. On every way out (the child exits, the deadline passes, an output
  cap is passed, or the awaiting request is cancelled) it sends SIGKILL to the child's
  whole process group, so a process the child started dies with the read, and it reaps
  the child, so no zombie or pipe is left. It learns that the child exited from a pidfd,
  or, on an interpreter built without `os.pidfd_open` (uv's python-build-standalone
  builds, issue #1807), from `os.waitid` with `WNOWAIT` on a thread of its own, not from
  `Process.wait()`, which asyncio wakes only once every pipe is closed, so a grandchild
  holding a pipe cannot hold the read to the deadline. A pidfd the kernel refuses, a
  watcher thread that cannot start, or a wait that fails ends the read as the reader
  failure 500, after the child is killed and reaped. A process that leaves
  the group by starting its own session is not covered; pdfplumber starts processes only
  in its `repair` mode, which the reader does not use. \
  Enforced in: `services/ai-orchestrator/app/services/capped_child.py` (`run_capped_child`, `_read_bounded`, `_exited`, `_pidfd_open`, `_exited_on_thread`, `_watch_exit`, `_killpg`, `MAX_STDERR_BYTES`); `services/ai-orchestrator/app/services/extractor.py` (`_extract_pdf`, `PDF_WALL_SECONDS`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_pdf.py` (`test_a_child_that_writes_without_end_is_killed_at_the_cap`, `test_a_child_that_ignores_sigterm_is_killed_at_the_deadline`, `test_a_grandchild_that_outlives_the_child_is_killed_with_its_group`, `test_cancelling_the_read_kills_and_reaps_the_child`, `test_the_reader_runs_under_uvloop`, `test_hostile_pdf_ends_inside_the_limits`, `test_the_shipped_cpu_and_wall_limits_are_the_pinned_values`, `test_without_pidfd_open_the_exit_is_watched_on_a_thread`, `test_the_pidfd_lookup_answers_what_the_interpreter_has`, `test_the_exit_watch_thread_sees_the_exit_and_leaves_the_child_unreaped`, `test_the_exit_watch_thread_takes_a_child_already_reaped_as_exited`, `test_an_exit_that_cannot_be_watched_is_a_start_failure_and_the_child_is_reaped`)
- **AI-UPLOAD-21.** How the child ended is read only from its exit status, the signal that
  ended it, and its last stderr line, which must match `HERD-PDF-STATUS <word>` exactly,
  with the word from a fixed set and an exit code that agrees with it; a parse error adds
  the exception's class name, which must be an identifier. Each outcome has one fixed
  answer, with no text from the file in the answer or the log (the log line is `pdf read
  refused` with the outcome word as `outcome`):

  | Outcome | How it is told | Answer |
  |---|---|---|
  | read | status `ok`, exit 0 | the text, cut to the budget with the `truncated` flag (AI-UPLOAD-6, AI-UPLOAD-23) |
  | memory limit | status `memory` (a MemoryError, alone or wrapped by pdfplumber), exit 3 | 400 `The PDF needs more memory to read than the reader allows; nothing was extracted` |
  | ended by the kernel | SIGKILL the service did not send, SIGSEGV, SIGABRT, or SIGBUS | 400 `The PDF reader was ended by the kernel (memory or hard CPU limit); nothing was extracted` |
  | CPU limit | SIGXCPU | 400 `The PDF needs more than 20 seconds of processing to read; nothing was extracted` |
  | wall-clock deadline | the service's kill at `PDF_WALL_SECONDS` | 400 `The PDF took longer than 30 seconds to read; nothing was extracted` |
  | parse failure | status `parse-error <ClassName>`, exit 2 | 400 `Failed to parse PDF (<ClassName>)` |
  | pdfplumber missing | status `unavailable`, exit 5 | 400 `PDF extraction not available: pdfplumber is not installed` |
  | reader failure | the child could not start, could not apply its limits (status `limits-failed`, exit 4), wrote past an output cap, or ended any other way (no status, a malformed one, one that disagrees with the exit code, another signal) | 500 `The PDF reader failed; nothing was extracted` |

  The "ended by the kernel" outcome does not tell memory from CPU: a SIGKILL the service
  did not send comes from the RLIMIT_CPU hard limit or the out-of-memory killer
  (AI-UPLOAD-22), and SIGSEGV, SIGABRT, and SIGBUS are how C code can end when an
  allocation fails under RLIMIT_AS. The child does not catch SIGXCPU, so the CPU soft
  limit normally ends it first with the CPU answer. \
  Enforced in: `services/ai-orchestrator/app/services/capped_child.py` (`classify`, `Outcome`); `services/ai-orchestrator/app/services/_pdf_child.py` (`_finish`, `caused_by_memory`, `EXIT_CODES`); `services/ai-orchestrator/app/services/extractor.py` (`_extract_pdf`); `services/ai-orchestrator/app/routes/generate.py` (`_read_uploads`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_pdf.py` (`test_the_status_is_read_strictly`, `test_a_child_that_exits_zero_with_a_malformed_status_is_a_reader_failure`, `test_a_child_that_cannot_start_is_a_reader_failure`, `test_a_child_without_pdfplumber_answers_the_unavailable_400`, `test_a_refusal_logs_its_outcome_word_and_no_file_text`, `test_caused_by_memory_follows_the_chain`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_hostile_pdf_answers_400_with_the_fixed_reason`, `test_read_uploads_maps_the_pdf_reader_outcomes`); `tests/integration/test_ai_generate_uploads.py` (`test_a_hostile_pdf_ends_with_the_memory_refusal_and_the_service_stays_up`)
- **AI-UPLOAD-22.** Every extraction runs under a concurrency cap, in one of two pools of
  the same shape, each service-wide (the service runs one uvicorn process). The `pdf`
  pool runs at most `MAX_CONCURRENT_PDF_READS` (2) children; the `file` pool runs at most
  `MAX_CONCURRENT_FILE_READS` (2) reads of every other type: tgz children (AI-UPLOAD-26),
  and JSON and text reads in worker threads of the service process. No tgz upload holds
  a PDF slot, so tgz reads cannot keep PDFs from being read. A read waits at most
  `PDF_SLOT_WAIT_SECONDS` or
  `FILE_SLOT_WAIT_SECONDS` (30) for a slot; when no slot is free and
  `MAX_PDF_READ_WAITERS` or `MAX_FILE_READ_WAITERS` (8) reads already wait, it does not
  wait at all. Either way the request answers 503 `The PDF reader is busy; try again
  shortly` or `The file reader is busy; try again shortly`, the status the route gives
  every other dependency it cannot use for now (429 is the per-user quota). One user may
  hold or wait for one PDF slot at a time: a second PDF read by the same user while the
  first is in flight is refused at once with the PDF busy answer. In the same way one
  user may hold or wait for one `file` slot for a tgz at a time (issue #1409); JSON and
  text reads carry no user. A slot, a place in line, and a user's mark are given back on
  every way out, cancellation included; an in-process read gives its slot back only when
  its thread ends, so a cancelled request does not let a third thread start beside two
  still running, and a child read gives it back once the child is killed and reaped.

  What is bounded how: a PDF or tgz child's memory and CPU are enforced by the kernel
  (AI-UPLOAD-19, AI-UPLOAD-26). An in-process read is bounded only by the upload cap and
  this concurrency cap, not by a kernel limit: the JSON parse holds up to about 32 times
  its upload (159 MiB, measured, for a 5 MiB array of empty nested arrays; 128 MiB for one
  of empty objects). Compose gives ai-orchestrator `mem_limit: 2048m` and
  `restart: unless-stopped`. The arithmetic: two PDF children of at most 512 MiB of address
  space (1024 MiB); two reads of the `file` pool of at most 192 MiB each, an in-process
  read's measured worst case rounded up or a tgz child's address-space limit,
  `TGZ_ADDRESS_SPACE_BYTES` (192 MiB; 384 MiB for the two); the uploads of every request that holds or waits for a slot, 2 + 8
  in each pool, at most 25 MiB each (500 MiB); and the service itself, 117 MiB resident
  after import, measured (128 MiB): 2036 MiB. Not counted: requests still reading their
  bodies, which hold up to 25 MiB each and whose number nothing caps; the memory limit is
  the backstop for them. If the container reaches the limit, the kernel kills a process in
  it: a child, which answers the "ended by the kernel" 400, or the service, which compose
  restarts. No test drives the container to the memory limit, so the kill and the
  restart policy are exercised by no test; the stack tests of the hostile PDF, the tgz
  past the entry ceiling, and the upload caps assert that the container is the same one,
  never restarted, after each refusal (issue #1408). \
  Enforced in: `services/ai-orchestrator/app/services/capped_child.py` (`acquire`, `acquire_slot`, `pool_state`, `ReaderBusy`); `services/ai-orchestrator/app/services/extractor.py` (`_extract_pdf`, `_extract_tgz`, `_extract_in_thread`, `TGZ_ADDRESS_SPACE_BYTES`, `MAX_CONCURRENT_PDF_READS`, `PDF_SLOT_WAIT_SECONDS`, `MAX_PDF_READ_WAITERS`, `MAX_CONCURRENT_FILE_READS`, `FILE_SLOT_WAIT_SECONDS`, `MAX_FILE_READ_WAITERS`); `services/ai-orchestrator/app/routes/generate.py` (`_read_uploads`, `generate`); `docker-compose.yml` (`mem_limit`, `restart`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_pdf.py` (`test_at_most_the_cap_of_children_run_at_once`, `test_one_pdf_read_at_a_time_per_user`, `test_every_way_out_of_a_pdf_read_gives_back_its_slot_and_its_user`, `test_a_cancelled_wait_for_a_slot_gives_back_its_place_and_its_user`, `test_in_process_reads_are_capped_and_a_cancelled_one_holds_its_slot`, `test_a_full_waiting_line_is_refused_at_once`, `test_a_second_cancellation_during_cleanup_still_reaps_the_child`, `test_cancellation_at_any_stage_logs_no_unretrieved_exception`); `services/ai-orchestrator/tests/test_extractor_tgz_child.py` (`test_one_tgz_read_at_a_time_per_user_and_never_a_pdf_slot`, `test_at_most_the_cap_of_tgz_children_run_at_once`, `test_cancelling_a_tgz_read_kills_the_child_and_gives_back_the_slot`); `services/ai-orchestrator/tests/test_generate.py` (`test_read_uploads_maps_the_pdf_reader_outcomes`)
- **AI-UPLOAD-23.** An honest PDF reads as it did before issue #1202: the text and the
  `truncated` flag equal what pdfplumber's walk of every page, joined by a blank line and
  cut to the same budget, gives. The child stops the walk at the first page that takes the
  joined text past the budget, and writes at most one character past it, so the pages
  after that one are never parsed (a long manual reads in seconds) and the flag is still
  exact; at exactly the budget the walk goes on. \
  Enforced in: `services/ai-orchestrator/app/services/_pdf_child.py` (`read_pdf_text`, `main`); `services/ai-orchestrator/app/services/extractor.py` (`extract_files`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_pdf.py` (`test_honest_pdf_reads_as_the_reader_before_did`, `test_honest_pdf_texts_are_the_ones_the_builders_wrote`, `test_the_walk_stops_at_the_page_that_passes_the_budget`, `test_a_second_file_gets_what_the_first_left`)
- **AI-UPLOAD-24.** A JSON upload is printed piece by piece with the output of
  `json.dumps(indent=2, sort_keys=True)`, and the printing stops once it passes the
  character budget (issue #1202: indentation grows with depth, so a 91.8 KB upload printed
  to 82.8 million characters). A document nested too deep to parse or to print
  (RecursionError) is passed raw like one that is not JSON, never a 500. The parse itself
  runs in the service process, in a worker thread of the `file` pool (AI-UPLOAD-22): its
  memory is bounded by the upload cap times what Python makes of the parsed values (up to
  about 32 times, measured) and by that pool's cap, not by a kernel limit. \
  Enforced in: `services/ai-orchestrator/app/services/extractor.py` (`_extract_json`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_json.py` (`test_nested_arrays_print_at_most_the_budget_with_bounded_memory`, `test_nesting_past_the_parse_limit_is_returned_as_raw_text`, `test_recursion_in_the_printing_is_returned_as_raw_text`, `test_the_real_printer_recursing_past_the_limit_is_raw_text`, `test_honest_json_prints_exactly_as_before`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_json_nested_past_the_recursion_limit_answers_200`)
- **AI-UPLOAD-25.** A PDF or tgz read that ends at a resource limit (the memory, "ended by
  the kernel", CPU, or deadline answer of AI-UPLOAD-21 or AI-UPLOAD-27) is charged
  `LIMIT_REFUSAL_CHARGE_TOKENS` (20,000) input tokens against the caller's daily quota
  through `usage_repo.record_failed_usage`, so a user cannot hold the readers with hostile
  files for free; the 400 and its detail are unchanged, and a parse failure, or a tgz
  refused by one of its walk's own ceilings (AI-UPLOAD-8 to AI-UPLOAD-16), which ends at
  once, is not charged (the tgz charge since issue #1409). 20,000 is the chars/4 estimate (the repository's own fallback) of the
  default character budget of 80,000, what the largest honest upload could put in front of
  the model. With `AI_DAILY_TOKEN_QUOTA` 100,000, five such reads exhaust the day and the
  sixth request answers 429 before any read. With the default quota of 0 nothing is
  charged, as for every other usage row (AI-QUOTA-1); the per-user cap of AI-UPLOAD-22 is
  the bound that holds then. \
  Enforced in: `services/ai-orchestrator/app/routes/generate.py` (`generate`); `services/ai-orchestrator/app/services/extractor.py` (`LimitRefusal`, `PdfLimitRefusal`, `TgzLimitRefusal`, `LIMIT_REFUSAL_CHARGE_TOKENS`, `_extract_pdf`, `_extract_tgz`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_read_at_a_resource_limit_is_charged_against_the_quota`, `test_five_limit_refusals_exhaust_a_100k_quota`, `test_generate_tgz_past_the_readers_memory_limit_answers_400_and_is_charged`)
- **AI-UPLOAD-26.** Every tgz or tar.gz is read in a child process, never in the service
  process (issue #1409): no byte of the upload is decompressed by gzip or zlib or parsed
  by tarfile in the service, on any path. The extension decides the reader
  (`.tgz`, `.tar.gz`, in any case); there is no sniffing of content, and a member that is
  itself an archive or a PDF has no text extension, so the walk passes over it unread
  and no reader is started for it. The child is `sys.executable -I -B _tgz_child.py`,
  started as the PDF child is (AI-UPLOAD-19, AI-UPLOAD-20: empty environment, working
  directory `/`, its three pipes, its own process group, output caps, the group kill and
  reap on every way out, the wall-clock deadline). Before it reads the upload from stdin
  it sets on itself, soft and hard, `RLIMIT_AS` `TGZ_ADDRESS_SPACE_BYTES` (192 MiB),
  `RLIMIT_CPU` `TGZ_CPU_SECONDS` (5; the hard limit is 6), `RLIMIT_FSIZE` 0,
  `RLIMIT_NOFILE` `TGZ_NOFILE` (16), and `RLIMIT_CORE` 0, and reads each back; a limit
  that cannot be set or reads back different ends the child before the upload is read
  and answers the reader failure 500. The parent kills it at `TGZ_WALL_SECONDS` (15).
  The walk the child runs is the one AI-UPLOAD-8 to AI-UPLOAD-18 describe, with every code
  ceiling in place; the kernel's limits are the backstop behind them, so a decompression
  or parse path the ceilings miss costs one capped, killable process. The modules the
  child imports (the standard library and `herd_common.bounded_tar`) load before the
  limits; no upload byte is read until they are in force. The ceilings are fixed
  constants from measurement: the interpreter with the walk's modules maps 23 MiB; honest
  archives under the 5 MiB upload cap peaked at 27 MiB with the default character budget
  and 106 MiB with it raised to 10 million characters (ten million four-byte characters
  across nine members read whole), so the address space is over 1.8 times the larger and
  equals what the `file` pool's arithmetic already allows a read (AI-UPLOAD-22); the slowest honest walk measured, 10,000 PAX members with long UTF-8
  names, took 0.51 CPU seconds, so the CPU limit is about ten times that. \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`apply_limits`, `main`, `read_tgz_text`); `services/ai-orchestrator/app/services/extractor.py` (`extract_files`, `_extract_tgz`, `_extract_one`, `TGZ_ADDRESS_SPACE_BYTES`, `TGZ_CPU_SECONDS`, `TGZ_WALL_SECONDS`, `TGZ_NOFILE`); `services/ai-orchestrator/app/services/capped_child.py` (`run_capped_child`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_tgz_child.py` (`test_no_tgz_byte_is_decompressed_or_parsed_in_the_service_process`, `test_the_in_process_dispatch_refuses_a_tgz`, `test_nested_archives_and_pdfs_in_a_tgz_are_not_read`, `test_the_child_applies_every_limit_before_it_reads_the_upload`, `test_a_child_that_cannot_apply_its_limits_reads_nothing`, `test_a_child_given_the_wrong_arguments_reads_nothing`, `test_the_shipped_kernel_ceilings_are_the_pinned_values`, `test_the_shipped_address_space_reads_the_widest_honest_walk`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_tgz_of_consecutive_headers_that_recurse_answers_400`); `tests/integration/test_ai_generate_uploads.py` (`test_an_honest_tgz_and_a_text_file_are_read_and_reach_the_provider`, `test_each_kind_of_tgz_refusal_comes_back_from_the_reader_child`, `test_an_honest_tar_gz_reads_after_the_tgz_refusals`)
- **AI-UPLOAD-27.** How the tgz child ended is read as the PDF child's is (AI-UPLOAD-21),
  from its exit status, the signal that ended it, and its last stderr line, which must
  match `HERD-TGZ-STATUS <word>` with an exit code that agrees. A walk's own refusal
  comes back by name, `refused <name>`, and is accepted only for a name in
  `REFUSAL_DETAILS`; an unreadable archive comes back as `parse-error <ClassName>`. Each
  outcome has one fixed answer, with no text from the file or from an exception in the
  answer or the log (the log line is `tgz read refused` with the outcome word as
  `outcome`):

  | Outcome | How it is told | Answer |
  |---|---|---|
  | read | status `ok`, exit 0 | the text, cut to the budget with the `truncated` flag (AI-UPLOAD-6, AI-UPLOAD-28) |
  | a code ceiling | status `refused <name>`, exit 7 | 400 with that ceiling's detail (AI-UPLOAD-8, AI-UPLOAD-11, AI-UPLOAD-12, AI-UPLOAD-15, AI-UPLOAD-16) |
  | unreadable archive | status `parse-error <ClassName>`, exit 2 | 400 `Failed to read tgz archive (<ClassName>)` (AI-UPLOAD-10) |
  | memory limit | status `memory` (a MemoryError, alone or in the chain of the error raised), exit 3 | 400 `The tgz archive needs more memory to read than the reader allows; nothing was extracted` |
  | ended by the kernel | SIGKILL the service did not send, SIGSEGV, SIGABRT, or SIGBUS | 400 `The tgz reader was ended by the kernel (memory or hard CPU limit); nothing was extracted` |
  | CPU limit | SIGXCPU | 400 `The tgz archive needs more than 5 seconds of processing to read; nothing was extracted` |
  | wall-clock deadline | the service's kill at `TGZ_WALL_SECONDS` | 400 `The tgz archive took longer than 15 seconds to read; nothing was extracted` |
  | reader failure | the walk raised an error it does not name (status `failed`, exit 8), or the child could not start, could not apply its limits (status `limits-failed`, exit 4), wrote past an output cap or text that is not UTF-8, or ended any other way (no status, a malformed one, a refusal name not listed, one that disagrees with the exit code, another signal) | 500 `The tgz reader failed; nothing was extracted` |

  As for the PDF child, the "ended by the kernel" outcome does not tell memory from CPU,
  and the child does not catch SIGXCPU, so the CPU soft limit normally ends it first with
  the CPU answer. \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`_finish`, `caused_by_memory`, `EXIT_CODES`, `REFUSAL_DETAILS`, `STATUS_PREFIX`); `services/ai-orchestrator/app/services/capped_child.py` (`classify`, `Outcome`, `ChildResult`); `services/ai-orchestrator/app/services/extractor.py` (`_extract_tgz`, `TGZ_MEMORY_DETAIL`, `TGZ_KILLED_DETAIL`, `TGZ_READER_FAILED_DETAIL`, `tgz_cpu_detail`, `tgz_deadline_detail`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_tgz_child.py` (`test_a_tgz_past_the_address_space_limit_is_refused_and_this_process_survives`, `test_a_child_killed_mid_read_is_the_fixed_refusal`, `test_a_walk_past_the_cpu_limit_is_the_fixed_refusal`, `test_a_walk_past_the_deadline_is_killed_with_the_fixed_refusal`, `test_an_error_the_walk_does_not_name_is_the_reader_failure_and_logs_no_text`, `test_a_memory_error_in_the_walk_is_the_memory_refusal`, `test_a_memory_error_behind_a_named_error_is_the_memory_refusal`, `test_caused_by_memory_follows_the_chain`, `test_a_refusal_logs_its_outcome_word_and_no_file_text`, `test_each_way_a_child_can_end_has_one_fixed_answer`, `test_the_tgz_status_is_read_strictly`, `test_the_pdf_child_cannot_report_a_refusal_or_a_failure`, `test_every_refusal_has_a_fixed_status_line_and_detail`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_tgz_past_the_readers_memory_limit_answers_400_and_is_charged`)
- **AI-UPLOAD-28.** An honest tgz reads through the child exactly as it read in the service
  before issue #1409: the text and the `truncated` flag equal the walk's text cut to the
  budget and whether the walk passed it, byte for byte. The child writes the walk's text
  cut one character past the budget, so the flag is exact; every refusal keeps its
  detail and its status code. The tgz unit suite reads each archive it builds through the
  child and through the same walk in the test process and asserts the two agree. \
  Enforced in: `services/ai-orchestrator/app/services/_tgz_child.py` (`main`, `read_tgz_text`); `services/ai-orchestrator/app/services/extractor.py` (`_extract_tgz`, `extract_files`) \
  Pinned by: `services/ai-orchestrator/tests/test_extractor_tgz_child.py` (`test_honest_archives_read_through_the_child_as_the_walk_reads_them`, `test_a_second_file_gets_what_the_first_left`); `services/ai-orchestrator/tests/test_extractor_branches.py` (`test_tgz_small_archive_extracts_the_same_text_as_before`, `test_tgz_member_larger_than_the_budget_is_read_one_character_past_it`, `test_tgz_from_git_archive_extracts_the_same_text_as_without_its_global_header`, `test_tgz_pax_archive_with_long_utf8_paths_extracts`, `test_tgz_gnu_archive_of_the_entry_ceiling_with_long_names_extracts`)
- **AI-UPLOAD-29.** The service's shutdown is bounded around the capped children (issue
  #1741). The lifespan, after it stops the conversation sweeper and before it returns,
  waits at most `SHUTDOWN_DRAIN_SECONDS` (5, inside compose's stop grace period of 30 s) for every capped-child start still in progress and every background reap of a
  child whose request was cancelled during its start (AI-UPLOAD-20); a start that ends
  during the wait gets its reap, which is waited for too. The bound is one wall-clock
  bound from the call, however many waits it takes. Then it sends SIGKILL to the
  process group of every child of the service's event loop that started and whose reap
  asyncio has not recorded (`returncode` is None), an in-flight read's included, which
  that read reports as ended by the kernel. A start that ended in the very loop step of
  drain's last check has not yet recorded its child; its child is killed too, and it
  counts as a start still pending. If a start or a reap is still pending then, it logs
  one WARNING, `capped child drain: <starts> start(s) and <reaps> reap(s) still pending
  after 5 s`, and returns. Why: on CPython 3.12, the image's Python, a start still pending when the
  event loop closes never finishes (the loop's shutdown cancels the transport's pipe
  connection, and the transport's `_wait()` then waits for pipes that never connected;
  3.13 added a check for this case), so `asyncio.run` never returned and the container
  stopped only at the runtime's SIGKILL. A start still pending after the bound can still
  hang the loop's close on 3.12; the runtime's kill stays the last bound then. What
  ends the children then: compose gives ai-orchestrator `init: true` and a
  `stop_grace_period` of 30 s, after which Docker sends
  SIGKILL to the container's PID 1 (the init); the kernel then tears down the
  container's PID namespace and kills every process in it, every reader child
  included, whatever its process group. The 5 s are not all the grace: on SIGTERM
  uvicorn first gives the requests in flight 10 s (`--timeout-graceful-shutdown`) and
  cancels what is left, and the lifespan waits at most 5 s for cancelled assistant turns
  (AI-TURN-12) before drain starts. \
  Enforced in: `services/ai-orchestrator/app/services/capped_child.py` (`drain`, `SHUTDOWN_DRAIN_SECONDS`, `DRAIN_WARNING`, `_track_start`, `_STARTS`, `_CHILDREN`, `_BACKGROUND`, `_kill_and_reap`, `run_capped_child`); `services/ai-orchestrator/app/main.py` (`lifespan`) \
  Pinned by: `services/ai-orchestrator/tests/test_capped_child_drain.py` (`test_drain_waits_for_a_pending_start_and_its_reap`, `test_a_start_past_the_bound_is_one_warning_and_a_later_drain_ends_it`, `test_a_reap_past_the_bound_is_one_warning_and_the_child_is_killed`, `test_drain_kills_an_in_flight_read`, `test_drain_with_nothing_pending_returns_at_once_without_a_warning`, `test_drain_kills_only_unreaped_children_of_the_running_loop`, `test_the_bound_is_one_wall_clock_bound_across_the_waits`, `test_a_start_that_ends_in_the_step_drain_checks_is_killed_and_counted`, `test_a_start_that_ends_without_a_child_in_that_step_is_not_counted`, `test_drain_kills_the_whole_group_of_every_child_of_the_running_loop`, `test_the_lifespan_shutdown_drains_a_pending_start`, `test_the_lifespan_drains_with_the_shutdown_bound_after_the_sweeper_stops`)

**Out of scope.** Choosing ports: the proposal never names a port for a device-to-device
edge (section 8.3). Saving the canvas as the user's own topology, which the topology editor
does (`topology.md`).

### 8.3 Cabling-aware device resolution

**What it does.** The model names roles and templates; the orchestrator picks real devices
for them, and only devices the lab's cabling can actually connect for every proposed link.
When no such choice exists, the model gets one more chance; after that the user is told
which connections the lab cannot make.

**Surfaces.** `services/ai-orchestrator/app/services/generator.py` (`_resolve_devices`),
the pure search in `services/ai-orchestrator/app/services/resolver.py`, and cabling's
`POST /pathfind/batch` through `services/ai-orchestrator/app/services/cabling_client.py`.

**Rules.**

- **AI-RESOLVE-1.** Without a window, for each distinct proposed template the resolver
  fetches up to max(number of roles, `AI_RESOLVER_CANDIDATES_PER_TEMPLATE`) `AVAILABLE`
  `dut_only` devices with the caller's JWT, in inventory order, as before issue #1948. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`_resolve_devices`); `services/ai-orchestrator/app/services/inventory_client.py` (`fetch_available_devices`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_fetches_the_configured_candidate_count`, `test_generate_candidate_cap_above_availability_is_not_an_inventory_shift`, `test_generate_without_a_window_makes_todays_reads_and_echoes_no_window`); `services/ai-orchestrator/tests/test_inventory_client_window.py` (`test_without_a_window_the_requests_are_exactly_todays`)
- **AI-RESOLVE-2.** Fewer devices than roles, or a template no longer in the summary,
  answers 409 `Inventory shifted ...`; it is not repaired. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`_resolve_devices`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_returns_409_when_inventory_shifts`)
- **AI-RESOLVE-3.** A transport error, a non-2xx, or an unreadable body during the
  candidate fetch, or the fetch passing AI-RESOLVE-17's deadline, answers 503
  `Could not read inventory; no topology was generated. Retry the request.`; it is not
  repaired. The body is unreadable when `read_json_body` refuses it (not JSON, nested past
  the decoder's recursion limit, or not an object) or when `items` is missing or not a
  list of objects with a UUID `id` (issue #2032), so it is never read as no devices. \
  Enforced in: `services/ai-orchestrator/app/services/inventory_client.py` (`fetch_available_devices`, `InventoryUnavailableError`); `services/ai-orchestrator/app/services/generator.py` (`_resolve_devices`, `INVENTORY_UNAVAILABLE_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_503_when_inventory_fails_during_candidate_fetch`); `services/ai-orchestrator/tests/test_inventory_client.py` (`test_fetch_available_devices_raises_on_5xx`, `test_fetch_available_devices_transport_error_is_inventory_unavailable`); `services/ai-orchestrator/tests/test_peer_body_reads.py` (`test_an_unusable_inventory_list_is_inventory_unavailable`)
- **AI-RESOLVE-4.** Only edges whose two ends are device roles constrain the choice; an
  edge touching an element is ignored here, and no pathfind call is made when no
  device-to-device edge remains. \
  Enforced in: `services/ai-orchestrator/app/services/resolver.py` (`device_edges`); `services/ai-orchestrator/app/services/generator.py` (`_resolve_devices`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_ignores_element_edges_in_the_feasibility_check`); `services/ai-orchestrator/tests/test_resolver.py` (`test_element_role_edges_are_ignored`)
- **AI-RESOLVE-5.** The pairs asked about are every unordered pair of two different
  candidates across an edge's two roles, each pair once. \
  Enforced in: `services/ai-orchestrator/app/services/resolver.py` (`candidate_pairs`, `pair_key`) \
  Pinned by: `services/ai-orchestrator/tests/test_resolver.py` (`test_candidate_pairs_are_deduplicated_and_order_independent`)
- **AI-RESOLVE-6.** The pathfind call fails closed: a transport error, a non-200, a
  body that is not JSON, is nested too deep to parse, or is not an object, or a body whose
  `results` does not answer the pairs asked, one object a pair in the order asked
  (TOPO-PATH-7), each naming its pair, with a boolean `reachable` and an `error` that is
  text or null (issue #2249), stops generation with 503
  `Could not verify cabling paths; no topology was generated. Retry the request.`;
  reachability is never assumed, and a result left out is never read as "not reachable".
  A transport error is logged by its class name only. \
  Enforced in: `services/ai-orchestrator/app/services/cabling_client.py` (`fetch_pathfind_batch`, `_chunk_results`, `CablingUnavailableError`); `services/ai-orchestrator/app/services/generator.py` (`CABLING_UNAVAILABLE_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_503_when_pathfind_is_unavailable`, `test_pathfind_batch_fails_closed_when_cabling_cannot_answer`, `test_a_failed_pathfind_request_is_logged_by_class`); `services/ai-orchestrator/tests/test_single_peer_reads.py` (`test_the_paths_are_answered_in_the_order_asked`, `test_an_unusable_batch_of_paths_is_no_answer`, `test_generate_answers_the_cabling_503`)
- **AI-RESOLVE-7.** Pairs are sent in chunks of 200 per request with the caller's JWT and a
  20 second timeout. The chunks of one batch share one deadline, `PATHFIND_DEADLINE_SECONDS`
  (60; issue #2016). A proposal has no maximum number of roles, so at t seconds a chunk
  the deadline holds 60 / t chunks: 60 chunks (12,000 pairs) at one second. For
  example, an honest proposal is one or two chunks, and ten roles at eight candidates
  each ask at most 3,160 pairs, 16 chunks, 3.75 seconds each. A batch
  not finished by then fails closed as AI-RESOLVE-6, with none of the chunks that
  answered used. \
  Enforced in: `services/ai-orchestrator/app/services/cabling_client.py` (`PATHFIND_BATCH_CHUNK`, `PATHFIND_TIMEOUT_SECONDS`, `PATHFIND_DEADLINE_SECONDS`, `fetch_pathfind_batch`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_pathfind_batch_chunks_at_200_with_the_callers_jwt`, `test_the_generate_path_deadlines_are_the_sizes_their_rules_state`, `test_pathfind_batch_past_its_deadline_fails_closed`, `test_pathfind_batch_under_its_deadline_is_unchanged`, `test_generate_pathfind_past_its_deadline_is_the_cabling_503`)
- **AI-RESOLVE-8.** A pair result carrying `error`, or without `reachable: true`, counts as
  not reachable. Cabling answers a pair naming a device the caller cannot see with the
  same per-pair error as an unknown device (`topology.md`). \
  Enforced in: `services/ai-orchestrator/app/services/resolver.py` (`read_pathfind_results`) \
  Pinned by: `services/ai-orchestrator/tests/test_resolver.py` (`test_read_pathfind_results_extracts_reachability`)
- **AI-RESOLVE-9.** The search is deterministic: roles in order of fewest candidates, then
  most edges, then role name; candidates in inventory order; the first assignment where
  every edge lands on a reachable pair wins. \
  Enforced in: `services/ai-orchestrator/app/services/resolver.py` (`plan_assignment`) \
  Pinned by: `services/ai-orchestrator/tests/test_resolver.py` (`test_search_is_deterministic_for_the_same_input`, `test_backtracking_finds_the_reachable_pair_first_n_would_miss`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_resolves_to_the_reachable_devices_not_the_first_listed`)
- **AI-RESOLVE-10.** No device is given to two roles. \
  Enforced in: `services/ai-orchestrator/app/services/resolver.py` (`plan_assignment`, `_consistent`) \
  Pinned by: `services/ai-orchestrator/tests/test_resolver.py` (`test_two_roles_of_one_template_get_distinct_devices`)
- **AI-RESOLVE-11.** The resolver judges reachability only, never per-port capacity, by
  decision: port choice stays with cabling's fork-save resolver, and a stricter rule than
  the validator it pre-empts refused topologies HERD accepts (module docstring of
  `services/ai-orchestrator/app/services/resolver.py`; ADR 0006; issue #531). \
  Enforced in: `services/ai-orchestrator/app/services/resolver.py` (`plan_assignment`) \
  Pinned by: `services/ai-orchestrator/tests/test_resolver.py` (`test_hub_role_with_multiple_edges_may_reuse_one_reachable_device`)
- **AI-RESOLVE-12.** An edge with no reachable candidate pair at all is reported before any
  search runs, naming that edge. \
  Enforced in: `services/ai-orchestrator/app/services/resolver.py` (`plan_assignment`, `_edge_has_feasible_pair`) \
  Pinned by: `services/ai-orchestrator/tests/test_resolver.py` (`test_unreachable_edge_is_reported_with_no_candidate_pair`)
- **AI-RESOLVE-13.** The search stops after `AI_RESOLVER_MAX_SEARCH_STEPS` candidate trials
  (default 5000) and is then treated as infeasible, blaming the edges of the deepest role
  it could not place. \
  Enforced in: `services/ai-orchestrator/app/services/resolver.py` (`plan_assignment`) \
  Pinned by: `services/ai-orchestrator/tests/test_resolver.py` (`test_step_budget_exhaustion_reports_the_unsatisfied_edges`)
- **AI-RESOLVE-14.** An infeasible proposal is a repairable mistake: the model is
  re-prompted with one line per template pair that has no cabled path, from the same
  `AI_GENERATE_MAX_REPAIRS` budget; after it, the route answers 422
  `{"error": "topology_unconnectable", "pairs": [{source_role, target_role, source_template, target_template}], "message"}`.
  By decision a proposal is never returned flagged and no edge is dropped
  (`TopologyUnconnectableError` docstring; issue #828). \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`TopologyUnconnectableError`, `_unconnectable_error`, `_unconnectable_repair_feedback`, `generate_topology`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_unconnectable_repairs_then_returns_structured_422`)
- **AI-RESOLVE-15.** Each proposed device's `device` field holds the inventory device
  record the search chose. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`_resolve_devices`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_returns_proposal_when_ai_succeeds`)

- **AI-RESOLVE-16.** With a window (issue #1948), the candidates for each distinct
  proposed template are drawn the way AI-GEN-18 counts: one `GET /devices` of up to 500
  `dut_only` devices with the caller's JWT, kept by their status now as there (the start
  judged against the grace plus the review margin again, at resolution), then `POST /availability` in requests
  of at most 200 in inventory order, stopping once max(number of roles,
  `AI_RESOLVER_CANDIDATES_PER_TEMPLATE`) are answered free for the whole window. Those
  are the candidates, in inventory order, and AI-RESOLVE-2 to AI-RESOLVE-15 apply to them
  unchanged; fewer than the roles is AI-RESOLVE-2's 409. An inventory failure is
  AI-RESOLVE-3's 503 and an availability failure AI-GEN-19's. The reads have
  AI-RESOLVE-17's deadline. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`_resolve_devices`); `services/ai-orchestrator/app/services/inventory_client.py` (`fetch_free_devices`, `_free_devices_of_template`) \
  Pinned by: `services/ai-orchestrator/tests/test_inventory_client_window.py` (`test_a_device_booked_over_the_whole_window_is_not_counted_and_not_drawn`, `test_bookings_that_only_touch_the_window_leave_the_device_free`, `test_candidates_stop_asking_once_enough_are_free`, `test_exactly_the_wanted_number_free_in_a_chunk_stops_the_asking`, `test_candidates_short_of_the_count_return_what_is_free`, `test_the_start_now_line_is_the_grace_plus_the_review_margin`, `test_the_issues_sequence_no_longer_offers_the_reserved_device`, `test_a_failure_in_a_later_chunk_fails_the_whole_read`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_with_a_window_counts_and_resolves_only_devices_free_for_it`, `test_generate_offers_a_reserved_device_only_past_the_review_margin`, `test_generate_with_a_window_echoes_the_request_never_the_models`, `test_generate_availability_failure_while_resolving_is_503_and_not_repaired`)
- **AI-RESOLVE-17.** One resolution's candidate reads, with a window (AI-RESOLVE-16) or
  without (AI-RESOLVE-1), share one deadline set before the first,
  `RESOLVER_CANDIDATES_DEADLINE_SECONDS` (30; issue #2016), since each request's own 15
  second timeout bounds that request only. Per template the reads are one `GET
  /devices` and, with a window, up to three `POST /availability`. A proposal has no
  maximum number of templates (at most the summary's 500), so at t seconds a request
  the deadline holds 30 / (4 x t) templates with a window and 30 / t without: 125 and
  500 at 60 milliseconds. For example, ten templates cost at most 40 requests, 750
  milliseconds each. A read in flight at the deadline is cancelled and
  the route answers AI-RESOLVE-3's 503 at once: no repair, no further model call, and
  no candidate of the templates read so far is used. Each repair attempt's resolution
  has its own deadline. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`RESOLVER_CANDIDATES_DEADLINE_SECONDS`, `_resolve_devices`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_the_generate_path_deadlines_are_the_sizes_their_rules_state`, `test_generate_candidate_reads_past_their_deadline_are_503_and_not_repaired`, `test_generate_candidate_reads_under_their_deadline_are_unchanged`)

**Out of scope.** What makes two devices reachable, and the batch pathfinder's own limits
(`topology.md`).

### 8.4 Committing a proposal

**What it does.** When the user accepts a proposal, HERD creates a new topology from it,
checks that every connection can really be wired, and books a reservation for its devices;
optionally it then pushes each device's suggested configuration.

**Surfaces.** User interface `frontend/src/components/topology-editor/AICommitDialog.tsx`;
route `POST /commit` (body `CommitRequest`); the flow in
`services/ai-orchestrator/app/services/committer.py` (`commit_proposal`).

**Rules.**

- **AI-COMMIT-1.** Any signed-in user may commit; every upstream call (inventory, cabling,
  reservations, execution) carries the caller's JWT, so those services' own permission
  and visibility rules decide. No token answers 401. \
  Enforced in: `services/ai-orchestrator/app/routes/commit.py` (`commit`); `services/ai-orchestrator/app/services/committer.py` (`commit_proposal`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit.py` (`test_commit_requires_auth`, `test_commit_forwards_user_jwt_to_upstream`)
- **AI-COMMIT-2.** The body needs `topology_name` (1 to 100 characters, the bound of the
  topology it creates, TOPO-CRUD-1 in `topology.md`), `start_time`,
  `end_time` strictly after it, 1 to 200 devices, and a `purpose` of at most 500
  characters; otherwise 422, before the first upstream call. The device bound
  (`COMMIT_MAX_DEVICES`) is the most `device_ids` a reservation create takes
  (RES-CREATE-1 in `reservations.md`), counted as reservations counts it, a repeated
  device included, and located at `devices` (issue #2041, before which a commit of more
  learned it only after writing a topology); the purpose bound is below the
  reservation's (RES-CREATE-6). The two times are compared as the instants they name, a time
  with no offset taken as UTC as RES-CREATE-20 in `reservations.md` takes it, so a naive
  time paired with an aware one is judged, never a 500, and both are forwarded to
  reservations as written. \
  The commit also refuses, before the first upstream call, what the reservation create
  refuses for the request alone (issue #2223, before which each was learned only after
  writing a topology). A `device_id` that is not a UUID in a spelling the booking takes
  (hyphenated, alone, in braces, or after `urn:uuid:`, or 32 hex digits; digits in either
  case) is a 422 validation list located at it with the message reservations gives; one
  that is taken is forwarded, and answered in `config_results`, as written. The window goes
  through `booking_window`, the check of AI-GEN-1, with its 422 sentences as the detail: a
  time with no UTC equivalent, a start older than the grace, a start later than the ahead
  bound, and a window longer than the cap (RES-CREATE-20, RES-CREATE-4, RES-CREATE-19,
  RES-CREATE-5), each bound itself passing and 0 disabling the last two. They are judged
  at the instant the commit arrives, by the functions reservations' create calls and the
  same settings, so the commit refuses exactly what a create sent at that instant would.
  Reservations stays the judge: a start that is past the grace only by the time the
  reservation is created is refused there, and rolled back (AI-COMMIT-11). \
  Enforced in: `services/ai-orchestrator/app/schemas/generate.py` (`CommitRequest`, `TOPOLOGY_NAME_MAX_LENGTH`, `COMMIT_MAX_DEVICES`, `end_after_start`, `_aware`, `devices_not_empty`, `booked_device_id`, `BOOKED_DEVICE_ID`); `services/ai-orchestrator/app/services/booking_window.py` (`booking_window`); `services/ai-orchestrator/app/services/committer.py` (`commit_proposal`); `services/common/herd_common/reservation_window.py` (`window_instant`, `check_start_bounds`, `check_duration`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate_schemas.py` (`test_commit_request_topology_name_is_held_to_cablings_bound`, `test_a_commit_takes_as_many_devices_as_one_reservation`, `test_a_commit_of_one_device_more_is_refused_at_devices`); `tests/unit/test_commit_booking_bounds_parity.py` (`test_a_commit_takes_exactly_the_devices_a_reservation_takes`, `test_every_bounded_field_the_commit_forwards_is_bounded_by_the_commit_too`, `test_the_types_of_the_forwarded_fields_are_the_ones_the_commit_checks`, `test_a_device_id_is_held_to_the_type_of_a_booked_one`, `test_every_validator_of_the_booking_is_one_the_commit_answers_for`, `test_the_commit_calls_the_window_checks_the_booking_calls_with_the_same_settings`, `test_the_commit_judges_the_window_before_it_opens_a_client`); `services/ai-orchestrator/tests/test_commit_door.py` (`test_each_bound_passes_at_its_limit_and_refuses_just_past_it`, `test_a_bound_of_zero_is_off_and_a_grace_of_zero_takes_now`, `test_the_window_is_judged_by_the_instants_whatever_the_forms`, `test_a_window_the_booking_refuses_is_refused_with_no_call_to_a_service`, `test_a_window_just_inside_each_bound_is_booked`, `test_a_device_id_is_taken_in_each_spelling_the_booking_takes`, `test_a_device_id_the_booking_refuses_is_refused_with_no_call_to_a_service`, `test_a_device_id_is_forwarded_as_written`); `tests/unit/test_topology_name_bound_parity.py` (`test_ai_commit_route_holds_a_topology_name_to_cablings_bound`); `services/ai-orchestrator/tests/test_commit.py` (`test_commit_rejects_missing_devices`, `test_commit_of_more_devices_than_a_reservation_takes_calls_no_service`, `test_commit_of_as_many_devices_as_a_reservation_takes_books_them_all`, `test_commit_rejects_end_before_start`, `test_commit_compares_the_instants_whatever_the_forms`, `test_commit_forwards_the_times_as_written_whatever_the_forms`); `tests/integration/test_ai_commit_route.py` (`test_commit_missing_topology_name_rejected`, `test_commit_of_a_window_past_the_grace_leaves_no_topology`)
- **AI-COMMIT-3.** Before any write, every device's `config` is validated against the
  `connection_type` the request supplies; a missing config passes, and a config with no or
  an unregistered connection type, an unknown key, or a bad value answers 422 with nothing
  written; the 422 names the role, the field, and the rule, never the proposed value
  (`device-configuration.md`, CFG-SCHEMA-4). A config the check does not cover answers 422
  with the fixed text of CFG-SCHEMA-17, prefixed with the role. When each check runs is
  AI-COMMIT-22. The schema registry itself is `device-configuration.md`. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`commit_proposal`); `services/ai-orchestrator/app/services/config_validator.py` (`validate_device_config`, `registry_schema_for`, `judge_on_a_worker`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit.py` (`test_commit_rejects_config_without_connection_type`, `test_commit_rejects_config_on_unsupported_connection_type`, `test_commit_rejects_unknown_config_key`, `test_commit_rejects_out_of_range_vlan`, `test_commit_refusal_never_quotes_the_config`, `test_commit_allows_no_config_on_unknown_connection_type`); `services/ai-orchestrator/tests/test_commit_judgment.py` (`test_a_config_past_the_budget_is_a_422_that_quotes_nothing_and_writes_nothing`, `test_a_large_switch_is_committed`)
- **AI-COMMIT-4.** The canvas has one `deviceNode` per device whose `data` is
  `{device: {id}, label: <role>, topologyType: "PHYSICAL"}`, placed at the request's
  position or in a row; each device-to-device edge is `{id, source, target, data: {layer}}`;
  `selectedEdgeLayer` is `L2`. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`_build_canvas_data`) \
  Pinned by: `services/ai-orchestrator/tests/test_committer_error_paths.py` (`test_build_canvas_device_to_device_path_is_byte_for_byte_unchanged`); `services/ai-orchestrator/tests/test_commit.py` (`test_commit_happy_path_creates_topology_and_reservation`)
- **AI-COMMIT-5.** Each element becomes a `networkElementNode` in a second row; each
  device-to-element edge becomes an edge from the device carrying the first of that
  device's ports, in natural name order, not already taken by another attachment of the
  same device. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`_build_canvas_data`, `_select_element_port`, `_natural_port_key`) \
  Pinned by: `services/ai-orchestrator/tests/test_committer_error_paths.py` (`test_build_canvas_element_node_shape`, `test_build_canvas_attachment_edge_has_device_as_source_with_chosen_port`, `test_build_canvas_two_attachments_from_one_device_get_distinct_ports`); `services/ai-orchestrator/tests/test_commit.py` (`test_commit_with_element_produces_canvas_with_element_and_attachment`)
- **AI-COMMIT-6.** The port lookup answers "no ports" on a 404 or another 4xx, and the
  attachment is then dropped with a warning; a 5xx or a redirect answers 503
  `Failed to fetch ports for <role>: inventory answered HTTP <status>` and a transport
  error 503 `Failed to fetch ports for <role>`, before any topology is created, naming the
  device by its proposal role, never its id (issue #2152), with no upstream text. A 200
  whose body is not a list of objects each with an id and a text `name` answers 503
  `Failed to fetch ports for <role>: inventory's answer could not be read`, before any
  topology is created too, since inventory did not say the device has no ports (issue
  #2220). The lookups, one per device that attaches to an element, run one after
  another, each with a 15 second timeout, and share one deadline set before the first,
  `PORT_READS_DEADLINE_SECONDS` (20; issue #2016): a commit names at most 200
  devices (AI-COMMIT-2), and at t seconds a read the deadline holds
  20 / t reads, all 200 at 100 milliseconds each. A lookup still in flight at the
  deadline is cancelled and takes the transport error's 503 for its device, still before
  any topology is created. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`_fetch_device_ports`, `_ports_answered`, `_build_canvas_data`, `PORT_READS_DEADLINE_SECONDS`) \
  Pinned by: `services/ai-orchestrator/tests/test_committer_error_paths.py` (`test_fetch_device_ports_404_is_treated_as_no_ports`, `test_fetch_device_ports_5xx_raises_commit_error`, `test_fetch_device_ports_transport_failure_raises_commit_error`, `test_build_canvas_device_with_no_ports_skips_attachment_with_warning`, `test_the_port_reads_deadline_is_twenty_seconds`, `test_port_reads_past_their_deadline_fail_the_commit_closed`, `test_port_reads_under_their_deadline_are_unchanged`); `services/ai-orchestrator/tests/test_commit.py` (`test_commit_aborts_with_503_when_ports_fetch_hits_5xx`, `test_commit_port_reads_past_their_deadline_are_503_before_any_write`); `services/ai-orchestrator/tests/test_commit_peer_answers.py` (`test_a_port_list_it_cannot_use_fails_the_commit_before_any_write`, `test_a_port_named_with_a_superscript_digit_is_still_ordered`)
- **AI-COMMIT-7.** An edge naming an unknown role, or joining two elements, is dropped
  silently. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`_build_canvas_data`) \
  Pinned by: `services/ai-orchestrator/tests/test_committer_error_paths.py` (`test_build_canvas_skips_edge_with_unknown_role`)
- **AI-COMMIT-8.** After the checks of AI-COMMIT-22, which write nothing, the order is:
  create the topology (`POST /topologies {name}`), save the
  canvas, validate it, create the reservation (`POST /` with `device_ids`, `topology_id`,
  `purpose`, `start_time`, `end_time`). A refused topology create, answered with a 4xx, is
  relayed with its status as `Failed to create topology: <detail>`, and there is nothing to
  roll back. One answered with any other status that is not a success, a 503 included, may
  have stored its topology (cabling commits before it answers, and promises no 5xx that says
  otherwise; AI-COMMIT-23), so it is a 502 (issue #2430): `Failed to create topology:
  cabling answered HTTP <status>. Nothing was booked; an empty topology named "<name>" may
  be left in your topologies.` A create that succeeded with a body from which no topology id (a UUID) can be read answers
  502 `Failed to create topology: cabling's answer could not be read. Nothing was booked;
  an empty topology named "<name>" may be left in your topologies.`: without the id it
  cannot be deleted (issue #2220). `<name>` here and in AI-COMMIT-11 to AI-COMMIT-13 is the
  topology's name as the request gives it (issue #2322). A create with no answer is a 502 as well (issue #2259).
  When its request was never sent (the errors of `PUSH_NOT_SENT_ERRORS`: `ConnectError`,
  `ConnectTimeout`, `PoolTimeout`, `UnsupportedProtocol`): `Failed to create topology:
  cabling could not be reached. Nothing was created and nothing was booked; you can commit
  again.` After any other error of the request: `Failed to create topology: no answer came
  from cabling. Nothing was booked; an empty topology named "<name>" may be left in your
  topologies.` Either way no later step is called, no delete is sent, and one warning
  `ai_commit_topology_no_answer` logs the exception class, or the status of an answer that
  is neither a success nor a refusal. The save is judged by its status;
  its body is not read. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`commit_proposal`, `_create_topology`, `_create_reservation`, `_answered_id`, `TOPOLOGY_ANSWER_UNREADABLE_TEXT`, `TOPOLOGY_NOT_SENT_TEXT`, `TOPOLOGY_NO_ANSWER_TEXT`, `TOPOLOGY_ANSWER_ERROR_TEXT`, `PUSH_NOT_SENT_ERRORS`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit_lost_answers.py` (`test_a_topology_create_answered_with_no_refusal_says_what_may_be_left`, `test_a_topology_that_may_exist_is_always_named`); `services/ai-orchestrator/tests/test_commit.py` (`test_commit_happy_path_creates_topology_and_reservation`, `test_commit_surfaces_topology_create_failure_without_rollback`); `services/ai-orchestrator/tests/test_commit_peer_answers.py` (`test_a_topology_answer_it_cannot_read_is_a_502_that_says_what_may_be_left`, `test_a_save_is_judged_by_its_status_alone`); `services/ai-orchestrator/tests/test_commit_unknown_outcome.py` (`test_a_topology_create_with_no_answer_is_a_worded_502`)
- **AI-COMMIT-9.** The wireability check calls cabling's user-facing
  `POST /topologies/{id}/validate` and fails closed: a transport error, a 5xx, a redirect,
  or a success whose body is not JSON or is nested too deep to read, has no boolean
  `valid`, or has a `valid: false` whose `invalid_edges` is not a list of objects each with a text `edge_id`, a text
  `reason` with no UUID in it, and device ids that are text or absent, answers 503
  (`Failed to validate topology wireability: ...` naming which, with the status for a 5xx
  or a redirect and `cabling unreachable` for a transport error, never upstream text); another 4xx is
  relayed; only `valid: true` proceeds. What validate checks is `topology.md`. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`_validate_topology_wireable`, `_invalid_lines`, `VALIDATE_UNREADABLE_TEXTS`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit.py` (`test_commit_validate_5xx_fails_closed_with_503`, `test_commit_validate_transport_failure_fails_closed_with_503`); `services/ai-orchestrator/tests/test_committer_error_paths.py` (`test_commit_validate_non_json_200_body_fails_closed_with_503`, `test_commit_validate_body_missing_valid_key_fails_closed_with_503`); `services/ai-orchestrator/tests/test_commit_peer_answers.py` (`test_a_wiring_check_it_cannot_read_is_a_503_and_books_nothing`, `test_a_redirect_of_the_wiring_check_is_no_answer_to_it`)
- **AI-COMMIT-10.** `valid: false` answers 422
  `{"error": "topology_unwireable", "invalid_edges": [{edge_id, source_role, target_role, reason}], "message"}`,
  naming devices by proposal role (an id outside the proposal and a missing one are
  `unknown`); a device is matched by its canonical id, whatever form the commit sent.
  `edge_id` and `reason` are cabling's. Lines that reservations finds after this check
  passed are answered with the same detail (AI-COMMIT-11). \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`_invalid_lines`, `_unwireable`, `_roles_by_device_id`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit.py` (`test_commit_rejects_unwireable_topology_with_structured_detail`, `test_commit_names_an_unwireable_line_of_a_device_sent_in_upper_case`)
- **AI-COMMIT-11.** When the canvas save or the check fails, or the reservation create is
  refused, the new topology's delete is sent and the failure re-raised, with the statement
  of AI-COMMIT-13 when that delete did not succeed. A create is refused by a 4xx or a 503,
  which reservations answers for a booking it could not make (AI-COMMIT-23); a 500 is judged
  below, and any other status that is not a success is AI-COMMIT-12's booking with no
  answer. A refused reservation is relayed with
  reservations' status as `Failed to create reservation: <detail>`. A window-conflict 409
  (RES-CONFLICT-6) whose `conflicts` is a non-empty list of entries that each have a
  string `device_id` that is a UUID naming one of the commit's own devices (the two are
  compared as UUIDs, so another spelling of the same id, upper case, still matches, and
  the entry keeps reservations' spelling; text that is not a UUID never matches), a
  `free_at` string naming an instant, a boolean `free_at_is_lower_bound`, and a `busy` list of runs whose
  `start_time` and `end_time` are strings naming instants, or that id and none of those
  three fields, is relayed instead as 409 `{"error": "reservation_window_conflict",
  "message": "Failed to create reservation: <detail>", "conflicts": [...]}`, each entry
  rebuilt from the fields it has of those four alone, so no other key of the upstream body is relayed;
  any other 409 keeps the text relay (issue #2140). A refusal with `missing_device_ids`
  beside its `detail` (RES-CREATE-23) that names devices of the commit is relayed as
  `Failed to create reservation: <roles> not found in inventory`, their proposal roles in
  the commit's order, never their ids (issue #2152). A 422 with `unreachable_edges`
  beside its `detail` (RES-CREATE-23; cabling changed after the commit's own check) is
  answered as the 422 `topology_unwireable` of AI-COMMIT-10 (issue #2197) when the list
  is non-empty and every entry has two string device ids that each name one of the
  commit's own devices, compared as UUIDs, and a non-empty string `reason` with no UUID
  in it; each entry is rebuilt as the two roles and the reason, with an empty `edge_id`,
  since reservations names no line there. The reason is the `reason` cabling's
  validation gives a line, the field the commit's own check relays. Any other
  `unreachable_edges` value but null, with no device missing as above, is answered
  `Failed to create reservation: one or more proposed connections cannot be wired with
  the current cabling`, and logged as AI-COMMIT-21 logs a refusal it cannot read. Every
  `<detail>` here is shown as AI-COMMIT-21 says. A save answered with a redirect, which no
  service sends, is answered with status 502. \
  Once a reservation id (a UUID) is read from the answer of a create that succeeded,
  nothing is rolled back. When a create answered with a 2xx and no reservation id can be
  read from its body, or with a 500, which the create may have failed with after it booked
  (issue #2260), the commit sends the topology's delete and answers 502 by what became
  of it, since the create has ended by then and cabling refuses the
  delete while a reservation holds the topology (TOPO-DEL-2 in `topology.md`): \
  a 409 whose `detail.error` is `topology_in_use`: `The reservation was booked, but
  reservations' answer could not be read. The reservation and its topology "<name>" were
  kept; look for them on the Reservations page before you commit again.`; \
  a 204, the delete's one success: `Failed to create reservation: reservations' answer could
  not be read. Nothing was booked and nothing was kept; you can commit again.` (a
  reservation cancelled or ended before the delete holds no topology and reads as this); \
  any other answer, or none: `The reservation may have been booked: reservations' answer
  could not be read, and HERD could not check. A topology named "<name>" may be left; look
  on the Reservations page before you commit again.` \
  After a 500 each of the three has `reservations answered with an error (HTTP 500)` in
  place of `reservations' answer could not be read`. \
  The first and the last are followed, when `apply_configs` is true, by `No device
  configuration was applied.`: a push names the reservation, so none is sent. One warning
  `ai_commit_booking_answer_unreadable` logs the topology id, the booking's status, the
  reason code (`server_error` for a 500), and the outcome (`booked`, `not_booked`, or
  `unknown`) (issue #2220, before
  which the commit sent the same delete and answered AI-COMMIT-12's 502 whatever became of
  it). A create that timed out or lost its connection is not this case: it is
  AI-COMMIT-12's.
  Known gap, see #2554. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`commit_proposal`, `_create_reservation`, `_booking_refusal`, `_booked_id`, `_refused`, `_unreachable_lines`, `_unreadable_refusal`, `_delete_topology`, `_reservation_holds_topology`, `BOOKED_TEXT`, `NOT_BOOKED_TEXT`, `MAYBE_BOOKED_TEXT`, `BOOKING_ANSWER_UNREADABLE`, `BOOKING_ANSWER_ERROR`, `NO_CONFIG_APPLIED_TEXT`, `LINES_NOT_WIREABLE_TEXT`, `_window_conflicts`, `_roles_not_found`, `_as_uuid`, `RESERVATION_WINDOW_CONFLICT_ERROR`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit.py` (`test_commit_names_a_device_reservations_did_not_find_by_its_role`, `test_commit_keeps_the_text_relay_for_missing_ids_it_cannot_read`, `test_commit_names_lines_the_booking_found_unwireable_as_its_own_check_does`, `test_commit_answers_fixed_words_for_unreachable_edges_it_cannot_read`, `test_commit_answers_fixed_words_for_a_422_body_it_cannot_read`, `test_commit_takes_unreachable_edges_only_from_a_422`, `test_commit_rolls_back_topology_when_canvas_save_fails`, `test_commit_rolls_back_topology_when_reservation_fails`, `test_commit_rejects_unwireable_topology_with_structured_detail`, `test_commit_relays_a_window_conflict_as_its_structured_list`, `test_commit_relays_an_entry_of_the_device_id_alone_beside_one_with_times`, `test_commit_relays_every_conflict_in_reservations_order`, `test_commit_matches_a_device_spelled_another_way_as_the_same_uuid`, `test_commit_keeps_the_text_relay_for_a_409_it_cannot_read`, `test_commit_keeps_the_text_relay_for_another_status_with_a_conflicts_list`, `test_commit_reads_a_conflicts_list_only_beside_a_sentence`); `services/ai-orchestrator/tests/test_commit_peer_answers.py` (`test_an_unreadable_booking_is_told_by_what_became_of_the_delete`, `test_every_success_status_with_no_usable_body_is_judged_by_the_delete`, `test_a_booked_answer_it_cannot_read_keeps_the_booking_and_says_so`, `test_a_redirect_is_neither_a_success_nor_a_status_to_relay`); `services/ai-orchestrator/tests/test_commit_unknown_outcome.py` (`test_a_booking_that_ended_in_a_500_is_told_by_what_became_of_the_delete`, `test_a_refused_booking_is_rolled_back_with_its_own_status`); `tests/integration/test_ai_commit_route.py` (`test_commit_refused_for_a_booked_window_relays_the_conflict_list`)
- **AI-COMMIT-12.** The topology is deleted only when no live reservation holds it or will be
  made with it (issue #2260). A booking whose devices could not be reserved in inventory
  stays in the list as `FAILED`, holds nothing, and does not keep the topology (TOPO-DEL-2). A reservation create whose request may have been sent and got no answer
  (a timeout, a dropped connection, any exception of the request that is not in
  `PUSH_NOT_SENT_ERRORS`), or that got a status reservations does not send (a 5xx other
  than 500 and 503, or a redirect), may still be running, and cabling's delete guard cannot see a reservation that is
  not committed yet. The commit sends no delete and answers 502 `The reservation may have
  been booked: no clear answer came from reservations, and the booking may still be running.
  The topology "<name>" was kept. Wait a minute, then look on the Reservations page before you commit
  again; if the reservation is not there, you can delete the topology.`, followed by
  AI-COMMIT-11's `No device configuration was applied.` when `apply_configs` is true. One
  warning `ai_commit_booking_no_answer` logs the topology id and the exception class or the
  status. The commit does not ask whether the reservation exists: the create may commit
  after the question. The person settles it with what the pages already do: the reservation
  is listed once it is booked, and its topology's owner can delete a topology no reservation
  holds (TOPO-DEL-2). \
  A create whose request was never sent (`PUSH_NOT_SENT_ERRORS`) booked nothing: the
  topology's delete is sent and the answer is 502 `Failed to create reservation: reservations
  could not be reached. Nothing was booked; you can commit again.`, with one warning
  `ai_commit_booking_not_sent`. The statement of AI-COMMIT-13 follows when the delete did not
  succeed: cabling refuses a delete it cannot check with reservations (TOPO-DEL-3), so this
  is the usual answer while reservations is down. \
  Any other exception in the three steps after the topology create, such as a transport error
  of the save, also deletes the topology, since nothing was booked, and answers 502
  `Unexpected upstream failure (<ExceptionClass>)`, with the statement of AI-COMMIT-13 when
  the delete did not succeed; the exception is logged. A commit
  that is cut off, by a cancellation or because its process ends, sends nothing more, so
  a topology it had made is left, unless its delete was already sent. \
  The commit waits for the booking's answer for 163 seconds (`booking_timeout`; issue #2358,
  before which it gave up after 15 while a create may take longer), and 15 to connect,
  write, and get a connection. That is `booking_bound_seconds`, the 133 seconds
  reservations' own requests of one create may take together, each counted once at its
  timeout but for the last below, and `BOOKING_MARGIN_SECONDS` (30) for the locks on the
  devices, the database, and a slow connect: before its commit the devices the caller may see (10), the devices (10),
  and cabling's check (20); after it, for a window that starts within
  `RESERVATION_START_GRACE_SECONDS`, the devices marked reserved (three attempts of 10 with
  waits of 0.5 and 1), the copy of the topology (the same), the devices again (10), and
  each device that read left out, because the caller can no longer see it or it was deleted
  (RES-CONFLICT-10; 20). Those are asked for all at once, up to 200 of them, on a client that
  opens 100 connections, so each may wait 10 for a connection and then take 10. These are
  sums of time limits and not a hard limit: a client gives the connect and each read of an
  answer its timeout apart, so a connect that is slow as well, or an answer that comes in
  pieces, takes longer. A
  later start takes fewer steps and is given the same wait, since reservations decides which
  it is. A create that takes longer than the wait is still told as one that may have been
  booked. With every step at its own bound and each request counted once at its timeout, as
  above, a commit that pushes no configuration takes 258 seconds: the device read (15), the
  port reads (20), the topology's create, save, and check (15 each), the booking (163), and
  the delete (15). One with pushes takes 543, the pushes' `AI_COMMIT_CONFIG_DEADLINE_S`
  (300, AI-COMMIT-20) in place of the delete. The judgment of the configurations
  (AI-COMMIT-22), processor time before the first write, is in neither. The gateway sets no bound on an answer (its `readTimeout` bounds the request,
  OPS-GUARD-20), and the page gives up after 1,900 s (`MODEL_LIMIT_MS`), more than three
  times the longer sum, so with the default settings nothing HERD sets ends a commit first. What a browser, or a proxy in front of HERD, allows is not HERD's to set: one
  that gives up is AI-UI-24's case, and the commit goes on. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`commit_proposal`, `_create_reservation`, `_booking_may_be_running`, `BookingMayBeRunning`, `BOOKING_NO_ANSWER_TEXT`, `BOOKING_NOT_SENT_TEXT`, `booking_bound_seconds`, `booking_timeout`, `BOOKING_REQUEST_SECONDS`, `BOOKING_TOPOLOGY_CHECK_SECONDS`, `BOOKING_RETRY_WAITS_SECONDS`, `BOOKING_MARGIN_SECONDS`, `PUSH_NOT_SENT_ERRORS`) \
  Pinned by: `services/ai-orchestrator/tests/test_committer_error_paths.py` (`test_commit_unexpected_error_rolls_back_and_wraps_502`); `services/ai-orchestrator/tests/test_commit_unknown_outcome.py` (`test_a_booking_that_may_still_be_running_keeps_the_topology_and_says_so`, `test_a_commit_cancelled_while_it_books_sends_no_delete`, `test_a_commit_cancelled_before_it_books_sends_nothing_more`, `test_a_commit_that_carries_no_configuration_ends_by_the_same_rule`, `test_a_booking_that_was_never_sent_is_rolled_back`, `test_a_5xx_reservations_does_not_send_is_no_answer`, `test_no_order_of_events_leaves_a_reservation_whose_topology_is_gone`, `test_no_step_with_no_answer_leaves_the_route_as_a_500`); `services/ai-orchestrator/tests/test_commit_booking_wait.py` (`test_the_wait_is_the_sum_of_what_reservations_may_take_and_a_margin`, `test_only_the_booking_waits_longer_than_the_commits_other_requests`, `test_a_booking_answered_after_the_commits_other_timeouts_is_a_success`, `test_a_booking_past_its_bound_is_one_that_may_have_been_made`, `test_the_bound_counts_one_attempt_more_than_there_are_waits`); `tests/unit/test_booking_wait_parity.py` (`test_every_request_of_the_create_is_one_the_wait_counts`, `test_the_commit_sends_no_dynamic_request`, `test_each_request_has_the_timeout_the_wait_counts_for_it`, `test_each_retried_step_has_the_attempts_and_waits_the_wait_counts`, `test_each_function_on_the_way_to_a_request_calls_the_next_as_often_as_counted`, `test_nothing_on_the_way_repeats_or_sleeps_but_the_steps_named_for_it`, `test_the_requests_counted_as_made_at_once_are`, `test_a_create_that_asks_or_waits_once_more_is_found`, `test_a_create_that_takes_no_longer_passes`, `test_the_wait_is_the_sum_of_the_steps_of_the_longest_way_through_the_create`, `test_a_commit_that_pushes_nothing_ends_within_five_minutes`, `test_the_gateway_sets_no_bound_on_an_answer`); `frontend/src/test/api/ai.test.tsx` (`waits for a commit longer than for any other write`); `tests/integration/test_ai_commit_outcomes_live.py` (`test_a_booking_that_takes_longer_than_fifteen_seconds_is_a_booking_that_worked`)
- **AI-COMMIT-13.** The topology's delete never raises; a refusal (status 300 or above, for
  example 409 `topology_in_use` when the reservation was booked and its answer did not say
  so, AI-COMMIT-11) keeps the
  topology and logs `rollback_topology_delete_refused`. The delete guard itself is
  `topology.md`. \
  A failure after which the delete is sent as a rollback (AI-COMMIT-11's refusals,
  AI-COMMIT-12's create that was never sent, and its other exceptions) says what became of
  the topology (issue #2322). When cabling answered the delete with 204, its one success, the
  failure is answered as it is. After any other answer, or none, it keeps its status and is
  followed by `The new topology "<name>" could not be deleted and may be left in your
  topologies; you can delete it there.`: after a text, with a full stop between them when it
  has none, the text cut so that the two hold at most 1000 characters, what the dialog shows
  of one; and in a structured refusal (AI-COMMIT-10, the window conflict of AI-COMMIT-11) as
  the field `topology_left`, beside the other fields, which stay as they are. The field is
  absent when the topology was deleted. The statement says "may" because a delete with no
  answer may have worked, and a 404 may be a topology already gone. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`_delete_topology`, `_was_deleted`, `_rolled_back`, `TOPOLOGY_LEFT_TEXT`) \
  Pinned by: `services/ai-orchestrator/tests/test_committer_error_paths.py` (`test_delete_topology_swallows_exception`, `test_delete_topology_logs_a_refused_rollback`, `test_delete_topology_success_logs_nothing`); `services/ai-orchestrator/tests/test_commit_topology_left.py` (`test_a_refusal_whose_topology_was_deleted_says_only_its_reason`, `test_a_refusal_whose_topology_was_not_deleted_names_it_after_the_reason`, `test_an_ending_that_may_leave_the_topology_names_it`, `test_a_long_reason_is_cut_and_never_the_statement`, `test_the_limit_holds_for_a_reason_that_just_fits`, `test_the_topologys_name_is_not_logged`); `tests/unit/test_ai_commit_failure_words_parity.py` (`test_the_dialog_looks_for_words_the_statement_holds`, `test_a_refusal_with_its_statement_fits_in_what_the_dialog_shows`); `tests/integration/test_ai_commit_outcomes_live.py` (`test_a_refused_booking_whose_topology_cannot_be_deleted_names_what_is_left`)
- **AI-COMMIT-14.** With `apply_configs` false no execution call is made and
  `config_results` is empty. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`commit_proposal`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit.py` (`test_commit_skips_execution_when_apply_configs_false`)
- **AI-COMMIT-15.** With `apply_configs` true, each device without a config is `skipped`,
  and each with one gets execution `POST /execute` with `action: configure`, the
  reservation id, and the config as `method_kwargs`, one device after another; no
  `dry_run` flag is sent, so this is a real apply. Who may run it is execution's rule (`device-configuration.md`). \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`_apply_configs`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit.py` (`test_commit_apply_configs_calls_execution_per_device`)
- **AI-COMMIT-16.** A config push never fails or rolls back the commit. Execution answers
  `POST /execute` only once the configure's driver call has ended, so a push reads its
  answer for up to `EXECUTION_TIMEOUT_SECONDS`, read from the same variable execution's
  driver call is bounded by (default 30), plus `CONFIGURE_PUSH_MARGIN_SECONDS` (30), and
  takes the commit's 15 seconds to connect, write, and get a connection
  (`configure_push_timeout`; issue #2042, before which every push gave up reading after
  15 seconds and a configure of 15 to 30 seconds was reported failed while it ran). A push
  whose request never reached execution (`ConnectError`, `ConnectTimeout`,
  `PoolTimeout`, `UnsupportedProtocol`) records `failed` with
  `request failed (<ExceptionClass>)`. Any other exception, a read timeout or a dropped
  connection included, records `unknown` with `no answer from execution
  (<ExceptionClass>); the configure may still be running or may have finished` and no
  run id, since execution may have received the request and its run record holds the
  outcome. A 4xx, or the 503 execution answers before anything is run (CFG-EXEC-5 in
  `device-configuration.md`), records `failed` with its reason as AI-COMMIT-21 shows it, which for
  a 409 `driver_cannot_configure`, `device_has_no_driver`, or `device_configure_in_progress`
  (another configuration is running on the device, CFG-EXEC-22) is its structured `message`.
  Any other status that is not a success does not say that nothing was done (AI-COMMIT-23):
  it records `unknown` with `not confirmed: execution answered HTTP <status>, and the
  configure may have been applied; check the device` and no run id, and one warning
  `ai_commit_config_push_no_answer` logs the device id and the status (issue #2395). \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`_apply_configs`, `_push_config`, `configure_push_timeout`, `CONFIGURE_PUSH_MARGIN_SECONDS`, `PUSH_NOT_SENT_ERRORS`, `PUSH_REFUSES_WITH`, `PUSH_NO_ANSWER_TEXT`, `PUSH_ANSWER_ERROR_TEXT`, `_refusal_body`, `_shown_reason`); `services/ai-orchestrator/app/config.py` (`Settings`); `docker-compose.yml` (`EXECUTION_TIMEOUT_SECONDS`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit.py` (`test_commit_apply_configs_records_failure_without_rollback`); `services/ai-orchestrator/tests/test_committer_error_paths.py` (`test_apply_configs_records_request_exception_as_failed`, `test_apply_configs_non_success_status_marks_failed`, `test_apply_configs_driver_cannot_configure_reports_plain_message`, `test_apply_configs_device_has_no_driver_reports_plain_message`, `test_apply_configs_other_409_falls_back_to_generic_detail`); `services/ai-orchestrator/tests/test_commit_config_push_bounds.py` (`test_the_margin_is_thirty_seconds_and_the_deadline_three_hundred`, `test_the_push_waits_executions_configure_bound_plus_the_margin`, `test_each_push_is_sent_with_the_configure_timeout`, `test_a_configure_answered_after_fifteen_seconds_scaled_is_its_real_outcome`, `test_a_configure_past_the_push_timeout_is_unknown_never_failed`, `test_a_push_that_may_have_reached_execution_is_unknown`, `test_a_push_that_never_reached_execution_is_failed`); `tests/unit/test_execution_timeout_parity.py` (`test_every_service_defaults_the_configure_bound_alike`, `test_every_service_reads_the_same_variable_with_the_same_compose_default`); `tests/integration/test_execution_configure_gate.py` (`test_ai_commit_apply_configs_refuses_l3_device_via_execution_gate`); `services/ai-orchestrator/tests/test_commit_peer_answers.py` (`test_a_refused_push_it_cannot_read_is_a_failed_result`); `services/ai-orchestrator/tests/test_commit_lost_answers.py` (`test_a_push_answered_with_no_refusal_is_not_called_failed`, `test_a_push_execution_could_not_start_is_failed_with_its_sentence`, `test_the_commits_own_line_counts_such_a_push_as_unknown`)
- **AI-COMMIT-17.** A 2xx push counts as `success` only when its body's `status` is
  `SUCCESS`; another status counts as `failed`, with the run's `error` shown as
  AI-COMMIT-21 shows a sentence. A body that is not a JSON object, or one whose `status` is
  not text, whose `error` is neither text nor null or absent, or whose `id` is neither a
  UUID nor null or absent, says nothing of the
  outcome and counts as `unknown`, with no run id and the error `not confirmed: execution's
  answer could not be read, and the configure may have been applied; check the device`; one
  warning `ai_commit_config_push_answer_unreadable` logs the device id, the status, and the
  reason code. The commit answers 200 with the reservation's id all the same (issue #2220).
  Known gap, see #2562. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`_push_result`, `PUSH_ANSWER_UNREADABLE_TEXT`) \
  Pinned by: `services/ai-orchestrator/tests/test_committer_error_paths.py` (`test_apply_configs_handles_non_json_success_body`, `test_apply_configs_non_success_status_marks_failed`); `services/ai-orchestrator/tests/test_commit_peer_answers.py` (`test_a_push_answer_it_cannot_read_is_reported_as_not_confirmed`, `test_a_push_answer_with_a_status_and_no_run_id_is_its_outcome`); `services/ai-orchestrator/tests/test_commit_refusal_text.py` (`test_the_error_of_a_failed_run_is_shown_by_the_same_rule`)
- **AI-COMMIT-18.** Commit makes no model call and is not gated on provider configuration
  or the token quota. \
  Enforced in: `services/ai-orchestrator/app/routes/commit.py` (`commit`) \
  Pinned by: `tests/integration/test_ai_commit_route.py` (`test_commit_does_not_gate_on_ai_provider`)
- **AI-COMMIT-19.** A successful commit answers `{topology_id, reservation_id, config_results}`. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`commit_proposal`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit.py` (`test_commit_happy_path_creates_topology_and_reservation`)
- **AI-COMMIT-20.** All of one commit's pushes end by `AI_COMMIT_CONFIG_DEADLINE_S` (300)
  after they begin (issue #2042). A push still waiting then is cut off and records
  `unknown` with `no answer from execution before the commit's <N>s configuration limit;
  the configure may still be running or may have finished`; each later device with a
  config records `skipped` with `not attempted: the commit's <N>s configuration limit
  passed first` and is not pushed; a device without a config is `skipped` with no error,
  as before. `<N>` is the setting in its shortest form (`300`). The commit still answers
  200 with every device's result, so the longest it waits on its pushes is that deadline,
  and on one push `EXECUTION_TIMEOUT_SECONDS` plus 30 seconds (AI-COMMIT-16). After the
  pushes, when the deadline left any device unattempted, one warning
  `ai_commit_config_not_attempted` logs the reservation id, the count, the device ids,
  and the deadline, with no configuration and no result text (AI-LOG-6). At process
  start one warning is logged when `AI_COMMIT_CONFIG_DEADLINE_S` is below
  `EXECUTION_TIMEOUT_SECONDS` plus 30 (one configure that uses its whole bound is then
  cut off at the deadline); the value is used as set. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`_apply_configs`, `_push_config`, `PUSH_DEADLINE_IN_FLIGHT_TEXT`, `PUSH_DEADLINE_NOT_REACHED_TEXT`); `services/ai-orchestrator/app/config.py` (`Settings`, `warn_if_deadlines_below_their_request_bounds`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit_config_push_bounds.py` (`test_the_pushes_end_together_at_the_deadline`, `test_the_deadline_texts_name_the_default_in_whole_seconds`, `test_pushes_inside_the_deadline_are_unchanged`, `test_commit_answers_each_devices_known_outcome_within_the_deadline`, `test_the_devices_the_deadline_left_unattempted_are_logged_by_id_and_count`, `test_nothing_is_logged_as_unattempted_when_every_push_was_tried`); `services/ai-orchestrator/tests/test_config.py` (`test_a_commit_deadline_below_one_push_is_warned_of_once`, `test_the_commit_floor_follows_the_execution_timeout`)
- **AI-COMMIT-21.** The text the commit relays from another service's refusal (the
  topology create, save, and validate, the reservation create, a configuration push, the
  device read of AI-COMMIT-22) is a
  sentence (issue #2224): a `detail` that is text, as it came; a validation list, as
  `<field>: <message>` of each entry, the field being its location's parts joined with dots
  without the leading `body`, `query`, `path`, `header`, or `cookie`, or the message alone
  when it names no field, the first three entries joined with `; ` and then `(and <n>
  more)`, never a submitted value; or the text `message` of a `detail` that is an object.
  Any other answer (a body that is not a JSON object or cannot be read, a `detail` that is
  missing, blank, or of another form, a list with an entry that has no text message) is
  `the reason cannot be shown here (HTTP <status>)`, with one warning
  `ai_commit_refusal_unreadable` that logs the status and a fixed reason code of
  `herd_common.upstream_body` (`wrong_field` for the `detail`), nothing of the body. The
  answer keeps the status in every case. The text never holds an id (issue #2197): each UUID in it, with or without hyphens and in either
  case, that names a device of the commit is replaced by that device's proposal role
  where the device read, the reservation create, or a push is refused, and a text
  holding any other UUID is
  replaced whole by `the reason cannot be shown here (HTTP <status>)`, logged as
  `ai_commit_upstream_text_withheld` with the status, the count, and the first five ids,
  never the text. After that it is cut to 300 characters for a validation list and 1000 for
  any other, the last three then `...`. Ids stay in the answer as
  data: `device_id` in a window conflict and in `config_results`, and the `edge_id` of
  AI-COMMIT-10. \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`_shown_reason`, `_refusal_body`, `_unreadable_refusal`, `_shown_text`, `_roles_by_device_id`, `REASON_NOT_SHOWN_TEXT`, `_refused`, `_create_topology`, `_update_topology_canvas`, `_validate_topology_wireable`, `_booking_refusal`, `_require_devices`, `_push_config`, `_push_result`); `services/ai-orchestrator/app/services/refusal_text.py` (`refusal_sentence`, `bounded`, `LIST_MAX_ITEMS`, `LIST_MAX_LENGTH`, `SENTENCE_MAX_LENGTH`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit.py` (`test_a_refused_booking_never_shows_an_id`, `test_a_refused_topology_step_never_shows_an_id`, `test_a_refused_config_push_never_shows_an_id`, `test_commit_relays_a_window_conflict_as_its_structured_list`, `test_commit_keeps_the_text_relay_for_a_409_it_cannot_read`); `services/ai-orchestrator/tests/test_commit_refusal_text.py` (`test_a_refusal_is_relayed_as_a_sentence`, `test_a_detail_of_no_known_form_is_fixed_words`, `test_a_proxys_page_reaches_neither_the_person_nor_the_log`, `test_a_relayed_text_has_a_length_limit`, `test_an_id_is_named_or_withheld_before_the_text_is_cut`, `test_the_id_rule_holds_for_a_validation_list_and_a_message`); `services/ai-orchestrator/tests/test_commit_peer_answers.py` (`test_a_refusal_it_cannot_read_keeps_its_status`)
- **AI-COMMIT-22.** A commit's configurations are judged last before its first write, after
  every other check the commit makes before that write. In order: the window
  (AI-COMMIT-2); the connection type of every device that carries a configuration, a
  missing or unregistered one being the 422 of AI-COMMIT-3 whichever device it is; one
  `POST /devices/batch` read of inventory with the caller's JWT for every device of the
  commit; the canvas, with its port lookups (AI-COMMIT-6) and its size (413); then each
  configuration in the request's order, the first refusal being the answer. A device the
  read does not answer, one that does not exist and one the caller may not see alike, is
  refused with the status and text the booking gives for it, 422 `Failed to create
  reservation: <roles> not found in inventory`. A transport error, or any other exception
  of the request, answers 503 `Failed to
  fetch devices`, a 5xx or a redirect 503 `Failed to fetch devices: inventory answered HTTP <status>`, a
  200 whose body is not an object holding a list `items`, or an item of it without a UUID
  `id`, 503 `Failed to fetch devices: inventory's answer could not be read`, and a
  4xx is relayed as `Failed to fetch devices: <reason>` (AI-COMMIT-21); each is one
  warning `ai_commit_devices_fetch_failed` with the device count and the status, the
  error's class, or a fixed reason code. A commit that carries no configuration (none, or
  an empty one) makes no such read, and the booking alone judges its devices. The `manage`
  grant a push needs is not asked here: execution decides it for each push, and a refused
  push leaves the commit standing (AI-COMMIT-16). \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`commit_proposal`, `_require_devices`, `_not_found_in_inventory`); `services/ai-orchestrator/app/services/inventory_client.py` (`fetch_devices_batch`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit_judgment.py` (`test_a_window_the_booking_refuses_is_refused_with_nothing_judged`, `test_a_connection_type_with_no_schema_is_refused_before_any_config_is_judged`, `test_a_device_inventory_does_not_answer_is_refused_with_nothing_judged`, `test_the_commits_own_refusal_of_a_missing_device_is_the_bookings`, `test_a_device_read_that_gives_no_answer_ends_the_commit`, `test_a_port_read_that_fails_ends_the_commit_with_nothing_judged`, `test_a_canvas_too_large_to_save_is_refused_with_nothing_judged`, `test_each_config_is_judged_before_the_first_write_and_the_first_refusal_answers`, `test_a_commit_with_no_configuration_reads_no_device_and_judges_nothing`, `test_the_devices_are_read_once_with_the_callers_token_whatever_the_spelling`); `services/ai-orchestrator/tests/test_commit_unknown_outcome.py` (`test_a_device_read_with_no_answer_is_a_worded_503`, `test_a_commit_cancelled_before_it_books_sends_nothing_more`, `test_no_step_with_no_answer_leaves_the_route_as_a_500`)

- **AI-COMMIT-23.** One function, `outcome_of`, says what the end of each request of the
  commit means, from its answer's status or from the error that came in place of an answer
  (issues #2395 and #2430). There are four outcomes. A 2xx is done, though a caller that
  needs the body and cannot read it does not know what was done. A 4xx is a refusal: nothing
  was done. An error of `PUSH_NOT_SENT_ERRORS` is a request that was never sent. Any other
  error, a 5xx, and a redirect are an outcome that is not known, which is neither a failure
  nor a success. One service's 5xx is a refusal where that service promises it: a 503 of
  the reservation create (`BOOKING_REFUSES_WITH`, AI-COMMIT-11) and of a configuration push
  (`PUSH_REFUSES_WITH`, CFG-EXEC-5 in `device-configuration.md`). Cabling promises none for
  the topology create. The promise is the service's own, and in HERD's compose files the
  commit reaches each service with nothing between them; a proxy placed there must not
  answer 503 for a request it has already passed on (`docs/OPERATIONS.md`, "Scaling and
  sizing").
  A push that passed its deadline is judged where the deadline is
  (AI-COMMIT-20). No other function of `committer.py` reads a status class of httpx, calls
  `raise_for_status`, compares a status by order or by membership, divides or matches on
  one, or names an error that means not sent; a scan of the module's functions fails on one
  that does. `_refused`, which picks the status to relay, is not scanned. The scan does not
  see a judgment made by equality with one status, such as the booking's 500 (AI-COMMIT-11)
  and the delete's 204 (AI-COMMIT-13), one made through another name or on another value
  worked out from the status, such as its text, one that catches a base class of those
  errors, or one in another module. The answer of a write tool of the assistant is judged by
  the same function (AI-WRITE-5). \
  Enforced in: `services/ai-orchestrator/app/services/committer.py` (`outcome_of`, `Outcome`, `BOOKING_REFUSES_WITH`, `PUSH_REFUSES_WITH`, `PUSH_NOT_SENT_ERRORS`) \
  Pinned by: `services/ai-orchestrator/tests/test_commit_lost_answers.py` (`test_only_a_4xx_is_a_refusal_of_its_own`, `test_a_server_error_is_a_refusal_only_where_that_service_promises_it`, `test_an_error_after_the_request_may_have_left_is_not_known`, `test_an_error_before_the_request_left_is_not_sent`, `test_a_refusal_is_told_as_one_with_its_status_and_sentence`, `test_a_booking_answered_with_no_refusal_is_never_told_as_one`, `test_a_read_answered_with_no_refusal_is_a_503_that_names_the_status`, `test_a_save_answered_with_no_success_is_undone`, `test_a_request_with_no_answer_is_failed_only_when_it_never_left`, `test_a_success_in_the_wrong_shape_is_neither_a_success_nor_a_failure`, `test_a_rollback_with_any_end_but_its_success_names_the_topology`, `test_no_other_function_of_the_committer_judges_a_status`, `test_the_scan_finds_a_second_judgment`, `test_the_scan_leaves_an_honest_place_alone`)

**Out of scope.** The reservation's own create rules, including the second topology
validation reservations runs (`reservations.md`, RES-TOPO-3). The configure gate's rule
(`device-configuration.md`); this area only maps its 409s.

### 8.5 Reservation assistant

**What it does.** On a reservation they own, a user can ask questions in plain words and
get answers grounded in live data the assistant fetches with the user's own permissions.
When an operator turns on write tools, the assistant can also draft a configuration change
and schedule a dry run of it; the user reviews the captured commands and confirms before
anything real is applied.

**Surfaces.** User interface `frontend/src/components/reservations/AIAssistantTab.tsx`
(the streaming chat, the only assistant UI, section 8.12); routes
`POST /reservations/{id}/assistant` and `POST /reservations/{id}/assistant/stream`; tools
in `services/ai-orchestrator/app/services/tools.py`; persistence in
`services/ai-orchestrator/app/services/conversation_repo.py`; background work
`conversation_sweeper_loop` every `ASSISTANT_SWEEPER_INTERVAL_SECONDS`.

**Rules.**

- **AI-CONV-1.** A turn with no `conversation_id` reads the reservation through
  reservations `GET /{id}` and each of its devices through inventory `GET /devices/{id}`
  with the caller's JWT (8 at a time, 15 seconds per call, 30 seconds in all), and, beside
  the devices, its topology's name through cabling (AI-CONV-2). Because
  the reservation read is owner-only for every role (`reservations.md`, RES-VIEW-2), a non-owner,
  admin or superadmin included, gets 404 `Reservation not found`; a gather past its
  deadline answers 504. \
  Enforced in: `services/ai-orchestrator/app/services/reservation_context.py` (`gather_reservation_seed`, `_gather_seed_inner`); `services/ai-orchestrator/app/routes/reservation_assistant.py` (`get_reservation_seed_dep`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant_coverage.py` (`test_seed_dep_maps_not_found_to_404`, `test_seed_dep_maps_deadline_to_504`); `services/ai-orchestrator/tests/test_reservation_context.py` (`test_seed_gather_raises_when_reservation_not_found`, `test_seed_gather_respects_deadline`); `tests/integration/test_ai_assistant_tools.py` (`test_assistant_reservation_404_for_non_owner`)
- **AI-CONV-2.** The seed carries the reservation's `id`, `status`, `start_time`,
  `end_time`, `topology_id`, `topology_type`, `purpose`, and `owner_name`, and each
  device's `id`, `name`, `template_name`, `template_vendor`, `template_model`, and
  `status`; a device inventory answers 404 for is left out, except that one whose name the
  ended reservation kept (`reservations.md`, RES-VIEW-10; the read answers only the owner)
  is listed by its `id`, that name, and the status `deleted, or no longer visible to the
  user`, since inventory does not say which (issue #2150). It is stored with the first
  question as the position-0 user message. A reservation with a topology also carries
  `topology_name` right after `topology_id` (issue #2178), read once per conversation, on
  its first turn, while the devices are read: one `GET /topologies?id=<topology_id>&limit=1`
  to cabling with the caller's own JWT, never the internal token (`fetch_topology_name`).
  Any signed-in user may read any topology (TOPO-CRUD-2), so the name is one the asker
  could already read. The list is asked and not `GET /topologies/{id}` because it answers a
  topology's metadata without its canvas, so the answer stays small whatever the canvas
  holds, and because it names a topology whose stored canvas the single read refuses
  (TOPO-SHAPE-6). The read is not needed to answer, so it fails open: it has 5 seconds in
  all (`TOPOLOGY_NAME_TIMEOUT_SECONDS`), and a transport error, a timeout, a non-2xx answer,
  a body that is not an object holding a list under `items`, or a `topology_id` that is not
  a UUID (which sends no request) is logged once as
  `assistant_seed_topology_name_unavailable` with the error's class, status, and fixed
  reason only, never turning into the 503 of AI-CONV-3. Then, and when the answer holds no
  item with that id and a non-blank name, the seed carries `topology_description: a
  topology HERD could not name` in place of the name. A reservation without a topology
  reads nothing and carries neither. Both keys are the seed's own, never taken from the
  reservation's answer. Because any signed-in user can name a topology, the name is
  written on one line, each run of whitespace one space and `<` and `>` as `&lt;` and
  `&gt;`, so it can neither start a line of its own nor close the block. The base system
  prompt says so and tells the model to write the plain characters when it uses the name,
  so a topology named `a<->b`, which the seed writes `a&lt;-&gt;b`, is `a<->b` in a reply
  that follows it. No other value of the seed is escaped, and an `&` in the name is not
  either. A conversation whose seed was stored before issue #2178 keeps the seed it has. \
  Enforced in: `services/ai-orchestrator/app/services/reservation_context.py` (`_SEED_RESERVATION_FIELDS`, `_SEED_RENDERED_FIELDS`, `_SEED_DEVICE_FIELDS`, `_name_topology`, `_seed_line_text`, `render_seed_block`, `TOPOLOGY_NAME_TIMEOUT_SECONDS`, `UNNAMED_TOPOLOGY_DESCRIPTION`, `GONE_DEVICE_STATUS`); `services/ai-orchestrator/app/services/ai_client.py` (`RESERVATION_ASSISTANT_TOOL_SYSTEM_PROMPT`); `services/ai-orchestrator/app/services/cabling_client.py` (`fetch_topology_name`); `services/ai-orchestrator/app/services/conversation_repo.py` (`create`, `set_seed_with_question`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_context.py` (`test_seed_gather_returns_thin_bundle`, `test_seed_gather_skips_missing_devices`, `test_seed_names_a_gone_device_by_the_name_the_ended_reservation_kept`, `test_render_seed_emits_xml_blocks_without_topology`); `services/ai-orchestrator/tests/test_seed_topology_name.py` (`test_the_seed_names_the_topology_with_the_callers_own_token`, `test_the_topologys_id_is_matched_in_any_spelling`, `test_the_topology_is_read_beside_the_devices`, `test_a_reservation_without_a_topology_reads_and_says_nothing`, `test_a_failed_name_read_never_fails_the_seed`, `test_a_topology_id_that_is_not_a_uuid_costs_only_the_name`, `test_an_answer_that_does_not_name_the_topology_is_words`, `test_a_hanging_name_read_ends_at_its_own_bound`, `test_the_seeds_topology_keys_are_never_the_reservations_own`, `test_the_prompt_says_how_the_seed_writes_a_names_angle_brackets`, `test_a_topology_name_cannot_leave_its_line_or_its_block`); `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_stack_twin_the_seed_script_reads_the_topologys_name`); `tests/integration/test_ai_assistant_run_names.py` (`test_the_assistant_names_a_wiring_runs_switch_driver_and_the_topology`); `services/ai-orchestrator/tests/test_conversation_repo.py` (`test_create_persists_seed_as_first_user_message`, `test_set_seed_with_question_wraps_question_in_first_message`)
- **AI-CONV-3.** A transport error, any other non-2xx, or a body that cannot be used from
  reservations or inventory during the seed read answers 503
  `Could not read the reservation or its devices; retry the request.`, with no upstream
  text. A body cannot be used when it is not JSON, is nested too deep to parse, or is not
  an object that carries the id asked about, and, for the reservation, a list of UUIDs
  under `device_ids` (issue #2249). Only a 404 says that a record is not there: `null` or
  an empty object never does. \
  Enforced in: `services/ai-orchestrator/app/services/reservation_context.py` (`_get_record`, `_fetch_reservation`, `_fetch_device`, `ContextUpstreamUnavailableError`); `services/ai-orchestrator/app/routes/reservation_assistant.py` (`get_reservation_seed_dep`, `RESERVATION_CONTEXT_UNAVAILABLE_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_context.py` (`test_seed_gather_reservations_non_2xx_is_upstream_unavailable`, `test_seed_gather_transport_error_is_upstream_unavailable`, `test_seed_gather_device_5xx_is_upstream_unavailable`, `test_seed_gather_non_json_reservation_body_is_upstream_unavailable`); `services/ai-orchestrator/tests/test_reservation_assistant_coverage.py` (`test_seed_dep_maps_upstream_unavailable_to_503`); `services/ai-orchestrator/tests/test_single_peer_reads.py` (`test_only_a_404_says_a_record_is_not_there`, `test_an_unusable_seed_record_is_unavailable_never_not_found`, `test_the_first_turn_answers_the_seeds_503`)
- **AI-CONV-4.** A turn with a `conversation_id` requires a conversation created by this
  caller for this reservation id; anything else, including another user's conversation,
  answers 404 `Conversation not found`. \
  Enforced in: `services/ai-orchestrator/app/services/conversation_repo.py` (`get_or_404`); `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_prepare_turn`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_second_turn_with_unknown_conversation_id_returns_404`, `test_second_turn_with_other_users_conversation_id_returns_404`, `test_stream_unknown_conversation_id_returns_404`, `test_stream_other_users_conversation_id_returns_404`); `services/ai-orchestrator/tests/test_conversation_repo.py` (`test_get_or_404_returns_none_for_wrong_reservation`)
- **AI-CONV-5.** A later turn reads neither the reservation nor its devices again. No
  turn, first or later, is refused because of the reservation's status; each tool call is
  decided by the owning service (AI-TOOL-2). \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_prepare_turn`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_later_turn_reads_neither_the_reservation_nor_its_devices`)
- **AI-CONV-6.** A turn is stored whole or not at all. Its question is in memory while the
  model works and is written together with the reply, in one short transaction at the
  turn's end; a conversation's row is written with its first turn. A turn that fails without
  a side effect leaves no conversation row or trailing user message behind, and neither does
  a process that is killed at any step before that transaction is committed (issue #2557). \
  Enforced in: `services/ai-orchestrator/app/services/conversation_turn.py` (`open_first`, `open_later`, `store`); `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_prepare_turn`, `_store_turn`, `_discard_turn`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_buffered_failure_leaves_no_orphan_and_next_turn_succeeds`, `test_stream_failure_leaves_no_orphan_and_next_turn_succeeds`, `test_stream_no_answer_leaves_no_orphan`); `services/ai-orchestrator/tests/test_reservation_assistant_coverage.py` (`test_prepare_turn_asks_with_the_history_and_the_question`); `services/ai-orchestrator/tests/test_assistant_turn_hold_live_pg.py` (`test_a_killed_process_leaves_a_whole_turn_or_none_and_its_hold_ends`)
- **AI-CONV-7.** Each loop iteration is stored as an `ASSISTANT` message with every block
  the model returned (save the tool calls of a reply that ends the loop, AI-LOOP-9, and a
  too-deep input, kept as a placeholder, AI-TOOL-14) and, when tools ran, one `TOOL`
  message with their results; the next turn replays them as stored, save an unanswered
  tool call (AI-LOOP-9) and the masking of tool results (AI-TOOL-13), and an unknown
  stored block type raises. \
  Enforced in: `services/ai-orchestrator/app/services/conversation_repo.py` (`append_assistant_turn`, `load_messages`, `_json_to_block`) \
  Pinned by: `services/ai-orchestrator/tests/test_conversation_repo.py` (`test_append_assistant_turn_stores_assistant_and_tool_result_in_order`, `test_load_messages_rehydrates_all_block_types`, `test_json_to_block_raises_on_unknown_type`)
- **AI-CONV-8.** After each stored turn, while the conversation holds more than
  `ASSISTANT_MAX_TURNS` messages (the seed counted) or more than
  `ASSISTANT_HISTORY_TOKEN_BUDGET` estimated tokens (characters divided by 4), the oldest
  user message after the seed is deleted together with the assistant and tool messages
  that follow it; the seed is never deleted. \
  Enforced in: `services/ai-orchestrator/app/services/conversation_repo.py` (`evict_to_budget`, `_estimate_tokens_in_blocks`) \
  Pinned by: `services/ai-orchestrator/tests/test_conversation_repo.py` (`test_evict_to_budget_drops_oldest_pair_when_over_turn_cap`, `test_evict_to_budget_respects_token_budget`)
- **AI-CONV-9.** Every `ASSISTANT_SWEEPER_INTERVAL_SECONDS` the sweeper deletes every
  conversation, with its messages, whose `last_used_at` is older than
  `ASSISTANT_CONVERSATION_TTL_HOURS`; a failed cycle is logged and the loop continues.
  The delete re-applies the cutoff, so a conversation used during the cycle survives. A
  conversation a running turn holds (AI-CONV-14) is passed over, and so is one whose row is
  locked, which is not waited for; if that turn leaves nothing, the conversation is as idle
  as before for the next cycle. An idle conversation whose hold has ended is deleted. \
  Enforced in: `services/ai-orchestrator/app/services/conversation_repo.py` (`expire_idle`); `services/ai-orchestrator/app/tasks/conversation_sweeper.py` (`conversation_sweeper_loop`) \
  Pinned by: `services/ai-orchestrator/tests/test_conversation_repo.py` (`test_expire_idle_deletes_old_conversations_and_keeps_recent`, `test_expire_idle_custom_ttl_setting_moves_the_cutoff`); `services/ai-orchestrator/tests/test_conversation_sweeper.py` (`test_run_sweeper_cycle_deletes_idle_conversations`, `test_loop_swallows_cycle_exception_and_keeps_running`); `services/ai-orchestrator/tests/test_transcript_retention.py` (`test_a_conversation_used_during_the_lookups_is_not_deleted`); `services/ai-orchestrator/tests/test_assistant_turns_of_one_conversation_live_pg.py` (`test_the_sweeper_passes_over_an_idle_conversation_whose_turn_runs`); `services/ai-orchestrator/tests/test_assistant_turn_hold_live_pg.py` (`test_a_turn_beside_the_sweepers_delete_is_whole_or_not_there`, `test_the_sweeper_waits_for_no_locked_conversation`)
- **AI-CONV-13.** While `AI_PURPOSE_CLASSIFICATION_ENABLED` and
  `AI_PURPOSE_INCLUDE_TRANSCRIPTS` are both on, the sweeper keeps an idle conversation
  whose reservation is not terminal, or is terminal with `purpose_classification_pending`
  true (requested, no suggestion yet, and the sweep's attempts below the cap, RES-INTERNAL-7
  in `reservations.md`), so the end pass can read the transcript
  (AI-PURPOSE-6). It asks reservations `GET /internal/{id}` with the internal token once
  per reservation per cycle, 8 at a time, after its read transaction ends, and fails
  closed: a transport error, a missing token, a non-200 other than 404, a malformed body
  (not JSON, nested too deep to parse, not an object, without the id
  asked about, a `status` that is not text, or a pending flag that is not a boolean;
  issue #2249), or an unknown status keeps the conversation and logs `conversation_retention_lookup_failed`; a 404 releases it. One
  reservation's answer never stops the cycle for the others. With either flag off no
  lookup is made and AI-CONV-9 applies unchanged (issue #1039). \
  Enforced in: `services/ai-orchestrator/app/services/conversation_repo.py` (`expire_idle`); `services/ai-orchestrator/app/services/transcript_retention.py` (`reservation_keeps_transcript`, `transcripts_owed_to_classifier`) \
  Pinned by: `services/ai-orchestrator/tests/test_transcript_retention.py` (`test_a_live_reservation_keeps_its_transcript`, `test_a_terminal_reservation_awaiting_classification_keeps_its_transcript`, `test_a_terminal_reservation_already_classified_releases_its_transcript`, `test_an_unknown_reservation_releases_its_transcript`, `test_an_unclear_answer_keeps_the_transcript`, `test_an_unreachable_reservations_service_keeps_the_transcript`, `test_a_missing_internal_token_keeps_the_transcript`, `test_the_sweep_keeps_only_what_the_classifier_still_owes`, `test_the_sweep_asks_once_per_reservation`, `test_without_a_transcript_reader_the_plain_ttl_applies_with_no_lookup`, `test_a_failed_lookup_is_logged_by_reason_and_status`, `test_the_sweep_releases_a_transcript_whose_classification_hit_the_attempt_cap`); `services/ai-orchestrator/tests/test_single_peer_reads.py` (`test_one_unusable_answer_keeps_its_conversation_and_no_other`)
- **AI-CONV-10.** `ASSISTANT_CONVERSATION_TTL_HOURS` of 0 or less is refused at startup. \
  Enforced in: `services/ai-orchestrator/app/config.py` (`_validate_assistant_conversation_ttl_hours`) \
  Pinned by: `services/ai-orchestrator/tests/test_config.py` (`test_zero_or_negative_ttl_hours_rejected`)
- **AI-CONV-11.** `question` is 1 to 4000 characters; otherwise 422. \
  Enforced in: `services/ai-orchestrator/app/schemas/assistant.py` (`AssistantRequest`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_empty_question_rejected`, `test_oversize_question_rejected`)
- **AI-CONV-12.** The quota is checked before the seed read or any conversation work; an
  over-quota caller gets 429 and the model is not called. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_prepare_turn`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_over_quota_returns_429_without_calling_ai`, `test_stream_over_quota_returns_429_without_calling_ai`)
- **AI-CONV-14.** One turn of a conversation runs at a time. A later turn takes the
  conversation before the model is asked: in one short transaction it locks the row
  (`SELECT ... FOR UPDATE NOWAIT`), reads the history, and commits a hold, its own id in
  `turn_id` and the hold's end in `turn_held_until`. A question sent while another of the
  same conversation is still answered, from another window or after its reader left
  (AI-STREAM-8), is refused at once: 429 with `error` `conversation_busy` and `message`
  `The assistant is still answering an earlier question in this conversation. Wait until
  it has finished, then ask again.`, on the streaming route before its stream opens. It
  waits for no other turn and stores nothing. The hold is ended with the turn: by the
  transaction that stores it, or, for a turn that leaves nothing, right after its rollback.
  A question sent after that reads the turn whole, or nothing of it when it failed. The hold
  is in the database and judged by the database's clock, so this holds between processes of
  the service too. \
  **The hold ends by itself**, `ASSISTANT_OVERALL_DEADLINE_S` plus `HOLD_MARGIN_SECONDS`
  (45) after it was taken, 135 seconds by default, because the process of its turn can be
  killed; the next question is then answered. A start of the service ends every hold that
  is left (`end_holds_of_before`), so after a kill and a restart the next question need not
  wait for that. The deadline bounds the loop, and the margin
  what comes after it: 5 seconds for the tools' client to close (AI-TURN-4), 30 for a
  pooled connection, and the turn's last statements. A turn still running when its hold ends
  loses nothing by that alone: it stores its answer as long as the row names it. Once a
  later question has taken the conversation, or it was deleted, the earlier turn writes
  nothing into it and is told as one that could not be saved (AI-TURN-11). A hold whose end
  could not be written logs the WARNING `ai_conversation_hold_not_ended` and ends by
  itself. \
  The row is locked by the owner's statement only: a
  caller AI-CONV-4 refuses gets that 404 whether or not a turn runs in the conversation,
  and a turn of one conversation never makes a question in another busy. A row lock lasts a
  few statements: that of another question, of a turn being stored, or of the sweeper's
  delete (AI-CONV-9). A question that meets one gets this 429 too, and a 404 after a
  delete. No read of a conversation (AI-PURPOSE-6) takes the lock or is refused by the
  hold. A first turn holds nothing: no caller can name its conversation before it is
  stored. \
  Enforced in: `services/ai-orchestrator/app/services/conversation_turn.py` (`open_later`, `store`, `let_go`, `end_holds_of_before`, `HoldLostError`, `HOLD_MARGIN_SECONDS`); `services/ai-orchestrator/app/main.py` (`lifespan`); `services/ai-orchestrator/app/services/conversation_repo.py` (`get_or_404`, `ConversationBusyError`); `services/ai-orchestrator/app/models/conversation.py` (`AssistantConversation`); `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_prepare_turn`, `CONVERSATION_BUSY_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_assistant_turns_of_one_conversation_live_pg.py` (`test_a_question_sent_while_another_is_answered_is_refused_and_later_sees_the_whole_turn`, `test_a_question_after_a_turn_that_failed_sees_nothing_of_it`, `test_a_conversation_that_is_not_the_askers_is_refused_without_waiting`, `test_turns_of_other_conversations_do_not_wait`, `test_pairs_of_turns_at_the_same_moment_leave_whole_conversations`); `services/ai-orchestrator/tests/test_assistant_turn_hold_live_pg.py` (`test_a_killed_process_leaves_a_whole_turn_or_none_and_its_hold_ends`, `test_a_hold_lasts_as_long_as_its_turn_may`, `test_a_hold_is_written_and_judged_by_the_databases_clock`, `test_a_start_of_the_service_ends_the_holds_of_the_process_before`, `test_of_two_questions_after_a_killed_turn_one_is_answered`, `test_a_turn_that_outlived_its_hold_never_writes_over_a_later_one`, `test_a_turn_that_outlived_its_hold_is_stored_while_nobody_took_its_place`, `test_a_question_that_meets_a_row_lock_waits_for_nothing`, `test_a_refused_question_leaves_no_lock_while_it_is_told`, `test_a_hold_that_cannot_be_ended_still_leaves_the_tokens_booked`); `services/ai-orchestrator/tests/test_assistant_turn_not_saved.py` (`test_a_turn_whose_conversation_is_no_longer_its_own_writes_nothing_into_it`); `services/ai-orchestrator/tests/test_conversation_repo.py` (`test_only_a_locked_row_is_told_as_a_busy_conversation`); `services/ai-orchestrator/tests/test_assistant_turn_ends_once.py` (`test_a_turn_that_cannot_begin_gives_its_place_back`); `tests/integration/test_ai_assistant_tools.py` (`test_a_turn_that_waits_on_the_mock_holds_its_conversation_and_no_connection`)
- **AI-LOOP-1.** Each loop call sends the system prompt, the history, the active tools,
  automatic tool choice, and the per-call timeout `ASSISTANT_PER_CALL_TIMEOUT_S`. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`_turn_events`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_tool_loop_passes_timeout_to_provider`, `test_tool_loop_uses_auto_tool_choice_during_loop`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_every_request_of_a_turn_carries_the_same_settings_and_the_growing_history`)
- **AI-LOOP-2.** The loop continues only while the stop reason is `tool_use` and the reply
  holds at least one tool call; all tool calls of one reply are dispatched concurrently and
  their results returned in order under their call ids. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`_turn_events`, `_dispatch_calls`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_tool_loop_one_tool_call_then_text`, `test_tool_loop_parallel_tool_calls_in_one_turn`, `test_tool_loop_exits_when_stop_reason_is_max_tokens_with_text`); `services/ai-orchestrator/tests/test_provider_round_trip.py` (`test_parallel_tool_calls_preserve_each_id_in_order`, `test_tool_use_id_round_trips_into_next_turn`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_reply_that_asks_for_tools_and_holds_no_call_ends_the_turn`)
- **AI-LOOP-3.** After `ASSISTANT_MAX_TOOL_ITERATIONS` tool rounds, the closing call is
  made: one request with the same tools every loop call of the turn sent and a tool
  choice of none, the base system prompt, and an added "exhausted your tool budget"
  user message; its text is the answer. The history that request sends holds the
  turn's tool calls and results, and neither provider documents a request with tool
  blocks in its history and no tools defined, so the tools stay; the tool choice of
  none, which both document (Anthropic `tool_choice` `{"type": "none"}`,
  OpenAI-compatible `tool_choice` `"none"`), is what forbids another tool round. Each
  provider sends `tools` with every tool choice, none included, in its own form (the
  Anthropic provider leaves out auto, the API's default when tools are present), and
  sends neither field when a call has no tools. Not every endpoint honors that request,
  so the closing call makes exactly one more request, the same one with no tools and so
  neither field on the wire (the closing call's shape before issue #1929), in two
  cases: the endpoint refused the first as a bad request, which is the SDK's
  `BadRequestError` (HTTP 400) or `UnprocessableEntityError` (HTTP 422) of either
  provider (`PROVIDER_REFUSED_ERRORS`; for example an Anthropic-compatible
  endpoint with no none choice, such as vLLM before 0.17.0); or it answered the first
  with tool calls and no text, as an endpoint that ignores the choice can (Ollama's
  OpenAI-compatible endpoint does not support `tool_choice`). Every other failure of
  the first request (another status such as 401, 403, 429, or 5xx, a timeout, an
  unreachable endpoint) raises as it did, and a failure or an empty answer of the
  second ends the turn as a single closing call's did (AI-LOOP-4); there is never a
  third request. A first reply with text is the answer whatever calls it holds, and a
  first reply with neither text nor calls raises as AI-LOOP-4 says, with no second
  request. The fallback is logged once as `ai_assistant_closing_call_fallback` with its
  reason and the error's class and status only. The turn's token usage counts every answered
  request, the discarded first reply included, and a refused request reports none;
  the turn's iteration count is the loop's, and the
  `ai_assistant_iteration_cap` log names the closing requests made. The closing call
  is buffered on the streaming route as well, so no frame is sent from a request it
  refused or a reply it discarded. A model that returns tool calls in the reply kept
  is answered as AI-LOOP-9 says: the calls are not dispatched and not stored. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`_closing_call`, `CLOSING_CALL_NUDGE`, `PROVIDER_REFUSED_ERRORS`, `_turn_events`, `_closing_reply`, `RESERVATION_ASSISTANT_TOOL_SYSTEM_PROMPT`); `services/ai-orchestrator/app/services/providers/anthropic_provider.py` (`_build_kwargs`, `_tool_choice_to_anthropic`, `REQUEST_REFUSED_ERRORS`); `services/ai-orchestrator/app/services/providers/openai_provider.py` (`call`, `_tool_choice_to_openai`, `REQUEST_REFUSED_ERRORS`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_tool_loop_iteration_cap_forces_final_answer_with_tool_use_refused`, `test_streaming_iteration_cap_forces_buffered_final_answer`, `test_closing_call_fallback_counts_the_tokens_of_every_answered_request`, `test_a_failed_fallback_leaves_the_discarded_reply_tokens_in_the_callers_usage`, `test_a_closing_call_failure_that_is_not_a_refusal_is_not_retried`); `services/ai-orchestrator/tests/test_provider_round_trip.py` (`test_loop_refuses_tool_use_in_iteration_cap_followup_call`); `services/ai-orchestrator/tests/test_anthropic_provider.py` (`test_every_tool_choice_is_sent_with_the_tools`, `test_without_tools_no_tool_field_is_sent`); `services/ai-orchestrator/tests/test_openai_provider.py` (`test_every_tool_choice_is_sent_with_the_tools`, `test_without_tools_no_tool_field_is_sent`); `services/ai-orchestrator/tests/test_assistant_loop_ending_tool_call_route.py` (`test_a_turn_ended_by_a_reply_holding_tool_calls_replays`, `test_each_sdk_raises_the_class_the_stand_in_raises`, `test_the_closing_call_falls_back_once_to_no_tools`); `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_the_closing_call_after_the_cap_is_answered_by_the_mock`); `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_iteration_cap_exceeded_still_returns_200`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_the_log_lines_of_a_turn_that_reaches_its_cap`, `test_a_turn_at_its_cap_ends_with_the_closing_replys_stop_reason_or_the_last_one`)
- **AI-LOOP-4.** The closing call's reply (the fallback's, when AI-LOOP-3 made one)
  holding no text raises `AIError`. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`_closing_reply`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_tool_loop_iteration_cap_with_no_text_raises_aierror`, `test_streaming_iteration_cap_no_text_raises_aierror`)
- **AI-LOOP-5.** A reply that ends the loop with no text raises `AIError`
  (`AI returned no text content`) when no tool was dispatched in this turn; when at least
  one was (even one that errored), the answer becomes `NO_SUMMARY_FALLBACK_ANSWER`, stored
  as a text block, and `ai_assistant_no_text_after_tools` is logged. When the outcome of a
  write of the turn is not known (AI-WRITE-7), the answer is
  `NO_SUMMARY_UNKNOWN_WRITES_ANSWER` instead, which does not invite the person to ask
  again, followed by the list of AI-TURN-10; the turn is a finished one all the same,
  `incomplete` null (issue #2468). \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`_turn_events`, `_no_summary_answer`, `NO_SUMMARY_FALLBACK_ANSWER`, `NO_SUMMARY_UNKNOWN_WRITES_ANSWER`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_buffered_no_text_exact_error_wording`, `test_buffered_no_text_after_tool_dispatch_returns_fallback_and_persists`); `services/ai-orchestrator/tests/test_ai_client.py` (`test_tool_loop_no_text_after_successful_tool_returns_fallback`, `test_tool_loop_no_text_after_failed_tool_returns_fallback`, `test_tool_loop_no_text_after_tools_logs_warning`, `test_streaming_no_text_after_successful_tool_returns_fallback`, `test_streaming_empty_final_text_raises`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_the_log_line_of_a_turn_that_ends_without_a_word`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_a_turn_that_ends_without_a_word_names_its_writes_of_unknown_outcome`)
- **AI-LOOP-6.** The system prompt gains the documentation-tools section only when a
  documentation source is enabled (AI-DOCS-2). \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`reservation_assistant_system_prompt`, `RESERVATION_ASSISTANT_DOCS_TOOLS_PROMPT`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_tools.py` (`test_system_prompt_mentions_the_docs_tools_only_when_enabled`)
- **AI-LOOP-7.** The system prompt gains the write-tools section only when
  `AI_WRITE_TOOLS_ENABLED` is set. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`reservation_assistant_system_prompt`, `RESERVATION_ASSISTANT_WRITE_TOOLS_PROMPT`) \
  Pinned by: `services/ai-orchestrator/tests/test_assistant_system_prompt.py` (`test_system_prompt_has_the_write_tools_section_only_when_enabled`)
- **AI-LOOP-8.** The loop appends finished iterations and token counts to objects the route
  passed in, so a later failure still sees what completed. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`_turn_events`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_with_tools_segments_and_usage_reflect_partial_progress_on_raise`, `test_streaming_segments_and_usage_reflect_partial_progress_on_raise`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_the_result_carries_the_turns_whole_usage_and_its_last_stop_reason`)
- **AI-LOOP-9.** A reply that ends the loop, whatever its stop reason (`end_turn`,
  which an OpenAI-compatible reply holding a call never has, AI-PROV-14, `max_tokens`,
  or another), and the closing reply after the iteration cap,
  whatever its stop reason (its request refuses tool use or, after the fallback of
  AI-LOOP-3, offers no tools, but a model can still return a call), are stored without their tool calls: the loop dispatches none of them, so none has a
  result, and both providers refuse a history that holds a tool call with no result, so
  keeping one would make every later turn of the conversation fail. The reply's text is
  stored as it came and is the answer. No result is written for a dropped call, since
  no handler ran and a result would read as if dispatch had (a call refused at dispatch
  is stored with the refusal dispatch returned, AI-TOOL-14), and the turn's `tool_calls`
  (AI-TURN-2) never listed it. A conversation stored before this rule (issue #1929) can
  hold such a call: each time a conversation is loaded for a provider call, a tool_use
  block that the message right after it does not answer with a tool_result of the same
  id is left out, before the masking of AI-TOOL-13; every answered call, the only kind
  the loop stores, and every other block are resent as stored, and the stored rows are
  never changed. One helper, `without_unanswered_tool_calls`, decides both, so a stored
  turn replays to either provider. A stored assistant message holding nothing but such
  calls would be resent empty; the loop stores none, since a reply that ends it with no
  text becomes the fallback of AI-LOOP-5 or raises `AIError`. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`_turn_events`); `services/ai-orchestrator/app/services/tools.py` (`without_unanswered_tool_calls`); `services/ai-orchestrator/app/services/conversation_repo.py` (`load_messages`, `_drop_unanswered_replayed_calls`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_stack_twin_a_reply_ending_the_turn_with_a_call_replays`); `tests/integration/test_ai_assistant_tools.py` (`test_a_reply_ending_the_turn_with_a_call_replays_on_the_mock`); `services/ai-orchestrator/tests/test_unanswered_tool_calls.py` (`test_with_no_answered_ids_every_call_is_left_out`, `test_exactly_the_answered_calls_are_kept_in_order`, `test_blocks_other_than_calls_are_kept_as_they_are`, `test_an_anthropic_reply_holding_calls_keeps_only_its_text_on_the_wire`, `test_an_openai_reply_holding_calls_keeps_only_its_text_on_the_wire`, `test_a_paired_history_is_resent_as_stored`, `test_only_the_unanswered_calls_of_a_mixed_history_are_left_out`, `test_a_result_two_messages_later_does_not_answer_a_call`, `test_a_result_in_an_assistant_message_does_not_answer_a_call`, `test_the_repair_leaves_user_messages_and_results_alone`, `test_an_unanswered_call_reusing_an_answered_id_leaves_the_result_masked`, `test_a_reply_that_ends_the_loop_is_kept_without_its_calls`); `services/ai-orchestrator/tests/test_assistant_loop_ending_tool_call_route.py` (`test_the_checkers_hold_each_rule`, `test_a_turn_ended_by_a_reply_holding_tool_calls_replays`, `test_a_conversation_stored_with_an_unanswered_call_replays`); `services/ai-orchestrator/tests/test_tool_input_depth.py` (`test_a_final_reply_holding_a_deep_tool_call_keeps_no_call`, `test_the_forced_closing_reply_holding_a_deep_tool_call_keeps_no_call`)
- **AI-TURN-1.** A finished buffered turn answers 200 with `answer`, `model` (the
  configured `AI_MODEL`), `input_tokens`, `output_tokens`, `stop_reason`, `tool_calls`,
  `tool_iterations`, `conversation_id`, `pending_apply`, and `incomplete: null`. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`reservation_assistant`, `_finish_turn`); `services/ai-orchestrator/app/schemas/assistant.py` (`AssistantResponse`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_happy_path_returns_answer`, `test_response_includes_tool_calls_array`, `test_first_turn_creates_conversation_and_returns_id`, `test_second_turn_with_provided_conversation_id_appends_to_existing`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_finished_turn_answers_the_loops_result_and_logs_what_it_spent`)
- **AI-TURN-2.** `tool_calls` lists every attempted call, in the order the calls started, refused
  and failed ones and ones the turn's end cut off included, each with `name`, an argument
  summary of at most 80 characters, `duration_ms`, and `error`. `error` is null only for a
  call that ended without one. A call the turn's end cut off, one whose connection is still
  closing included, carries `the turn ended before this call finished`, or, for a write
  whose request was in flight (AI-WRITE-7), the words of AI-WRITE-5 with the cause
  `the turn ended before it answered`; its `duration_ms` is the time up to then. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`dispatch`, `_summarise_args`, `ToolDispatcher`, `CALL_CUT_OFF_ERROR`, `WRITE_CUT_OFF_CAUSE`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_response_propagates_tool_error_in_summary`); `services/ai-orchestrator/tests/test_tools.py` (`test_dispatch_records_duration_and_args_summary`); `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_a_call_still_closing_is_listed_with_the_time_it_has_taken`, `test_a_call_that_ended_keeps_its_time_when_the_turn_ends_later`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_a_write_the_deadline_cancels_in_flight_is_named`, `test_a_cancelled_write_that_closes_after_its_sibling_is_named`)
- **AI-TURN-3.** `pending_apply` is the job of the turn's last `schedule_config_apply` call,
  by the order the calls started, that scheduled one or may have, whether the turn failed
  or finished; inventory may answer the calls of one reply in any order (issue #2470). It
  is null when there is no such call, when that call is a write of unknown outcome
  (AI-WRITE-7), and when its job's id could not be read (AI-WRITE-5): the dialog polls the
  job by its id, and an earlier job of the turn does not stand in for a later one that may
  exist. An earlier call of unknown outcome, a later one that scheduled nothing, and a call
  of another tool change nothing; a created config version never sets it. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_pending_apply`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant_coverage.py` (`test_pending_apply_is_the_dry_run_the_turn_scheduled`, `test_pending_apply_is_none_when_no_dry_run_landed`, `test_buffered_route_surfaces_pending_apply`); `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_buffered_timeout_after_propose_persists_turn_without_pending_apply`); `services/ai-orchestrator/tests/test_assistant_unreadable_answers_route.py` (`test_the_dialog_names_the_most_recent_job_or_none`, `test_a_job_whose_answer_is_read_still_opens_the_dialog`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_the_dialog_opens_for_the_last_job_or_not_at_all`, `test_of_two_jobs_of_one_reply_the_dialog_is_for_the_one_asked_for_last`, `test_a_later_job_that_lands_beside_a_cancelled_one_opens_the_dialog`, `test_a_later_call_of_another_tool_changes_nothing_for_the_dialog`)
- **AI-TURN-4.** `ASSISTANT_OVERALL_DEADLINE_S` bounds the model-and-tool loop only, on
  both routes; a turn's end (AI-TURN-11) runs outside it, once. So does the close of the
  tools' HTTP client: a loop that returned has finished, and one that failed keeps its own
  reason, also when the close raises or has not come back after
  `CLIENT_CLOSE_TIMEOUT_SECONDS` (5), which is one WARNING,
  `ai_tool_client_close_failed`, with the class only (issue #2513). \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_run_turn`); `services/ai-orchestrator/app/services/tools.py` (`ToolDispatcher`, `CLIENT_CLOSE_TIMEOUT_SECONDS`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_buffered_deadline_during_persist_does_not_interrupt_or_duplicate`, `test_buffered_deadline_during_persist_with_side_effect_persists_once`, `test_stream_deadline_during_persist_emits_done_not_error`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_client_that_does_not_close_changes_nothing_of_the_turn`, `test_the_whole_loop_has_one_deadline`); `services/ai-orchestrator/tests/test_assistant_turn_ends_once.py` (`test_a_loop_that_returned_is_finished_though_the_server_stops_before_its_end`)
- **AI-TURN-5.** A buffered turn that fails with no write side effect and no write of unknown
  outcome (AI-WRITE-7) is rolled back and answers 504
  `Assistant did not respond within <N>s` on the deadline, 503
  `AI provider is unreachable`, or 502 `Assistant call failed` for any other `AIError`
  (and for any other exception, AI-TURN-9); provider text never reaches the client. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`reservation_assistant`, `_finish_turn`, `_read_failure`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_overall_timeout_returns_504`, `test_buffered_provider_unreachable_returns_503`, `test_ai_error_returns_502`, `test_buffered_incomplete_turn_with_no_side_effect_still_rolls_back`); `services/ai-orchestrator/tests/test_reservation_assistant_coverage.py` (`test_buffered_route_ai_error_maps_to_502_with_generic_detail`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_a_turn_that_fails_after_a_write_that_did_not_land_is_rolled_back`, `test_a_deadline_before_the_write_is_sent_rolls_back`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_failed_turn_leaves_no_row_books_its_tokens_and_logs_one_line`)
- **AI-TURN-6.** The same failures after a write tool recorded a side effect, or after a write
  whose outcome is not known (AI-WRITE-7, issue #2265), keep the turn: the
  finished iterations plus a closing assistant message
  (`INCOMPLETE_AFTER_TOOLS_ANSWER`) are committed, and the route answers 200 with
  `stop_reason: "incomplete"`, `incomplete` set to `timeout`, `provider_unavailable`, or
  `ai_error`, and the real `tool_calls` and `pending_apply`. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_finish_turn`, `_stored_as`, `_read_failure`, `INCOMPLETE_REASON_TIMEOUT`, `INCOMPLETE_REASON_PROVIDER_UNAVAILABLE`, `INCOMPLETE_REASON_AI_ERROR`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_buffered_incomplete_turn_with_side_effect_persists_and_returns_200`, `test_buffered_timeout_after_propose_persists_turn_without_pending_apply`, `test_buffered_incomplete_turn_next_turn_replays_without_error`, `test_incomplete_log_carries_reason_as_its_own_key`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_a_turn_that_fails_after_a_write_nobody_confirmed_is_kept`, `test_an_unreachable_provider_after_a_write_nobody_confirmed_keeps_the_turn`, `test_a_write_the_deadline_cancels_in_flight_is_named`)
- **AI-TURN-7.** The closing message also names, under
  `Actions that landed before the failure:`, each call that recorded a side effect
  (AI-WRITE-8) and whose iteration was cut before it could be stored, by its tool's name,
  one line a call. The calls of the stored iterations are the first of the turn's records,
  one for each of their tool results; the calls after those are the cut iteration's. A
  stored call of the same tool, landed or refused, changes nothing, a 422 of
  `propose_config_change`, which carries no error, included (issue #2469). \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_closing_incomplete_text`, `INCOMPLETE_LANDED_ACTIONS_HEADER`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_buffered_mid_dispatch_gap_names_landed_tool_in_closing_message`, `test_closing_text_names_each_landed_call_of_a_cut_iteration_and_no_other`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_a_write_that_lands_after_a_refused_one_is_named_when_its_iteration_is_cut`)
- **AI-TURN-8.** A finished turn's tokens, and those of a turn AI-TURN-6 keeps, are recorded
  after the commit, best effort (AI-QUOTA-9): a stored turn is answered as what was stored,
  also when its tokens cannot be recorded (issue #2492). \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_finish_turn`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_assistant_records_usage_when_quota_enabled`); `services/ai-orchestrator/tests/test_reservation_assistant_coverage.py` (`test_buffered_route_records_usage_against_quota`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_a_stored_turn_whose_tokens_cannot_be_booked_is_answered_as_stored`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_stored_turn_is_held_to_the_history_budget_and_its_unreported_tokens_estimated`)
- **AI-TURN-9.** Any other exception the loop raises (an exception class none of the
  AI-TURN-5 branches names, such as a bug in a tool handler or a database error inside the
  loop) is handled like an `AIError`: before any write side effect or write of
  unknown outcome the turn is rolled back,
  the tokens already spent are metered, and the route answers 502 `Assistant call failed`,
  never FastAPI's plain 500; after either the turn is kept as AI-TURN-6 describes,
  with `incomplete: "ai_error"`. The response and the stored rows never carry the
  exception's text. Either way it logs one ERROR line, `ai_assistant_unexpected_error`,
  carrying `reservation_id`, `error_class`, and the traceback. This is the buffered twin of
  AI-STREAM-6 (#1280). \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_finish_turn`, `_read_failure`, `_log_failure`, `ASSISTANT_CALL_FAILED_DETAIL`, `INCOMPLETE_REASON_AI_ERROR`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_buffered_unnamed_exception_rolls_back_and_answers_502`, `test_buffered_unnamed_exception_after_a_landed_write_keeps_the_turn`, `test_buffered_unnamed_exception_meters_tokens_spent`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_an_unnamed_exception_after_a_write_nobody_confirmed_keeps_the_turn`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_failed_turn_leaves_no_row_books_its_tokens_and_logs_one_line`)
- **AI-TURN-10.** The closing message also names, under
  `Actions whose outcome is not known:` and after the list of AI-TURN-7 when there is one,
  every write of the turn whose outcome is not known (AI-WRITE-7), one line a call, whether
  or not its iteration is stored:
  `- <tool>: look under <section> on the device's page before asking for it again`, the
  section being `Configuration history` for `propose_config_change` and `Scheduled applies`
  for `schedule_config_apply`. The words are fixed: nothing of the answer or of the error is
  in them. A call is under one heading only, and one whose outcome is not known never sets
  `pending_apply` (AI-TURN-3). The stored message and the returned `answer` are the same
  text, and the next turn replays it (issue #2265). \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_closing_incomplete_text`); `services/ai-orchestrator/app/services/tools.py` (`unknown_writes_text`, `UNKNOWN_WRITES_HEADER`, `UNKNOWN_WRITE_LINE`, `WRITE_SUBJECTS`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_closing_text_lists_landed_and_unknown_actions_apart`, `test_closing_text_names_an_unknown_action_whose_iteration_is_stored`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_a_turn_that_fails_after_a_write_nobody_confirmed_is_kept`, `test_the_same_tool_landed_once_and_unknown_once_is_under_each_heading_once`, `test_two_cancelled_writes_of_one_tool_are_two_lines`, `test_two_unknown_writes_are_listed_in_the_order_they_were_asked_for`)
- **AI-TURN-11.** Every turn that started ends once, in one place for both routes, whatever
  ended its loop: a result, an error, the deadline, or a cancellation. The turn is stored
  (a result, or AI-TURN-6) or leaves nothing (AI-TURN-5). Its answer is built before the
  commit. Up to the commit, any failure, to build the answer or to save the turn, loses the
  turn: it is rolled back, the tokens its calls spent are recorded (AI-QUOTA-5), the
  buffered route answers 502 `Assistant call failed` and the streaming route sends the same
  words in its `error` frame, followed by the turn's writes (AI-TURN-13), and one ERROR line, `ai_assistant_not_saved` or
  `ai_assistant_stream_not_saved`, holds the traceback, the reservation's id, and, since no
  stored turn tells of them, the names of the tools whose writes landed and of those whose
  outcome is not known (issue #2514). After the commit nothing reports the turn as failed.
  A stored turn leaves one line with the same facts whichever way it was sent: reservation,
  conversation, model, input and output tokens, stop reason, question length, iterations,
  tool calls, and turn count. It is `ai_reservation_assistant` for a finished turn and the
  WARNING `ai_assistant_incomplete_after_tools`, with `reason`, for one of AI-TURN-6
  (issue #2515). A turn that cannot be rolled back records no tokens, since that commit
  could store a part of it. Known limit: a commit whose answer is lost on the way from the
  database is told as failed, although the turn may be stored. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_finish_turn`, `_stored_as`, `_store_turn`, `_discard_turn`, `_log_stored_turn`) \
  Pinned by: `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_turn_that_cannot_be_saved_is_rolled_back_logged_and_told_as_failed`, `test_a_turn_whose_answer_cannot_be_built_is_not_stored`, `test_a_turn_that_cannot_be_rolled_back_is_still_told_as_failed`, `test_a_finished_turn_answers_the_loops_result_and_logs_what_it_spent`, `test_a_failed_turn_that_wrote_answers_and_books_what_its_loop_spent`); `services/ai-orchestrator/tests/test_reservation_assistant_stream_terminal.py` (`test_persist_failure_after_a_finished_answer_ends_in_one_error_frame`, `test_failure_to_save_an_incomplete_turn_still_ends_in_one_error_frame`)
- **AI-TURN-12.** A service that stops ends the turns that still run. On SIGTERM the server
  waits 10 seconds for the requests in flight (`--timeout-graceful-shutdown` in the image's
  command) and then cancels them. A cancelled request cancels its turn's loop, which ends
  like any other failure: nothing is kept before a write, and from the write on the turn is
  stored as AI-TURN-6 says, `incomplete` `ai_error`, with the ERROR line of AI-TURN-9 or
  AI-STREAM-6 naming `CancelledError`. An end that has begun is carried through, whatever
  further cancellations come. The lifespan's shutdown waits at most `TURNS_DRAIN_SECONDS`
  (5) for the ends still running, and logs the WARNING `ai_assistant_turns_not_ended` with
  their count if any is left. Compose gives the service `stop_grace_period: 30s`, more than
  the three bounds of its shutdown together (AI-UPLOAD-29 is the third). A process that is
  killed records nothing, and the holds of its turns end by themselves (AI-CONV-14). \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_run_turn`, `_end_of`, `_TurnStream`, `drain_turns`, `TURNS_DRAIN_SECONDS`); `services/ai-orchestrator/app/services/uncancellable.py` (`uncancellable`); `services/ai-orchestrator/app/main.py` (`lifespan`); `services/ai-orchestrator/Dockerfile` (`CMD`); `docker-compose.yml` (`stop_grace_period`) \
  Pinned by: `services/ai-orchestrator/tests/test_assistant_turn_ends_once.py` (`test_a_turn_the_server_stops_is_ended_like_any_other`, `test_a_later_turn_the_server_stops_lets_its_conversation_go`, `test_one_cancellation_of_the_request_reaches_its_turn_and_is_not_lost`, `test_the_shutdown_waits_for_the_turns_the_server_cancelled`, `test_the_lifespan_waits_for_the_turns_before_it_returns`); `services/ai-orchestrator/tests/test_uncancellable.py` (`test_the_work_ends_through_every_cancellation_which_is_raised_after_it`); `tests/unit/test_ai_orchestrator_stop_grace.py` (`test_the_stop_grace_covers_every_bound_of_the_shutdown`)
- **AI-TURN-13.** An answer that reports a turn as failed names each write of the turn that
  landed or may have (issue #2559). A loop that fails after such a write keeps the turn
  (AI-TURN-6), so the case is the turn that could not be saved (AI-TURN-11): no stored turn
  tells of any of its writes. The 502's detail and the `error` frame's message are
  `Assistant call failed`, then, each after an empty line, the list of AI-TURN-7 with every
  call that recorded a side effect, whether or not its iteration had ended, and the list of
  AI-TURN-10. A turn that wrote nothing is told as `Assistant call failed` alone. The page
  shows the lines in the error bubble, up to its bound of 1000 characters for one message. A commit whose answer is lost is told the same way,
  its writes included, although the turn may be stored. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_not_saved`, `_with_writes`, `_finish_turn`) \
  Pinned by: `services/ai-orchestrator/tests/test_assistant_turn_not_saved.py` (`test_a_turn_that_cannot_be_stored_names_its_writes`, `test_a_turn_whose_conversation_is_no_longer_its_own_writes_nothing_into_it`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_turn_that_cannot_be_saved_is_rolled_back_logged_and_told_as_failed`); `services/ai-orchestrator/tests/test_reservation_assistant_stream_terminal.py` (`test_failure_to_save_an_incomplete_turn_still_ends_in_one_error_frame`); `frontend/src/test/components/AIAssistantTab.test.tsx` (`shows each write of a turn that could not be saved on a line of its own`)
- **AI-STREAM-1.** The streaming route does the token, provider, running-turns
  (AI-STREAM-9), quota, conversation, and seed checks before the stream opens, so their
  failures are ordinary HTTP statuses. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`reservation_assistant_stream`, `_begin_turn`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_stream_requires_auth`, `test_stream_503_when_api_key_blank`, `test_stream_over_quota_returns_429_without_calling_ai`, `test_stream_unknown_conversation_id_returns_404`); `services/ai-orchestrator/tests/test_assistant_turn_ends_once.py` (`test_a_question_over_the_bound_is_refused_before_anything_is_read`)
- **AI-STREAM-2.** Frames are `event: status` with `{message, tools, interim}` (`analyzing`
  or `running tools`), `event: token` with `{text}`, `event: done` with the same body as
  the buffered route, and `event: error` with `{message}`; the response sends
  `Cache-Control: no-cache` and `X-Accel-Buffering: no`. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_TurnStream`, `_send_events`, `_turn_frames`, `_sse`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_stream_emits_status_tokens_then_done`, `test_stream_status_frame_carries_interim_flag`); `services/ai-orchestrator/tests/test_reservation_assistant_coverage.py` (`test_sse_frames_event_and_json_data`, `test_stream_route_emits_status_token_done`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_the_stream_is_sent_unbuffered_and_uncached`)
- **AI-STREAM-3.** Text streams as it arrives; when a reply that streamed text turns out to
  call tools, the next `status` frame has `interim: true`, telling the client to discard
  that text. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`_turn_events`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_streaming_tool_turn_marks_interim_then_final_answer`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_streamed_turn_sends_its_events_in_this_order`, `test_a_streamed_turn_at_its_cap_sends_the_closing_replys_text_at_once`)
- **AI-STREAM-4.** Every streamed turn ends in exactly one `done` or `error` frame. Without
  a side effect or a write of unknown outcome (AI-WRITE-7): the deadline gives `error`
  `Assistant did not respond within <N>s`, an
  unreachable provider `AI provider is unreachable`, another `AIError`
  `Assistant call failed`, and a stream that ends without a result
  `Assistant produced no answer`, each after a rollback; with either the turn ends
  in `done` carrying `incomplete` (AI-TURN-6), `ai_error` for a stream that ends without a
  result. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_turn_frames`, `_send_events`, `_finish_turn`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_stream_emits_error_event_on_ai_failure`, `test_stream_provider_unreachable_emits_error_event`, `test_stream_overall_timeout_emits_error_and_leaves_no_orphan`, `test_stream_incomplete_turn_with_side_effect_returns_done_event`); `services/ai-orchestrator/tests/test_reservation_assistant_coverage.py` (`test_stream_route_no_done_event_emits_error_no_answer`); `services/ai-orchestrator/tests/test_reservation_assistant_stream_deadline.py` (`test_stalled_client_with_no_tool_gets_one_timeout_error`, `test_stalled_client_with_landed_tool_still_gets_one_done`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_a_turn_that_fails_after_a_write_nobody_confirmed_is_kept`, `test_a_write_the_deadline_cancels_in_flight_is_named`, `test_a_turn_that_fails_after_a_write_that_did_not_land_is_rolled_back`, `test_a_stream_with_no_result_keeps_a_turn_whose_write_may_have_landed`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_failed_turn_leaves_no_row_books_its_tokens_and_logs_one_line`)
- **AI-STREAM-5.** A reader holds nothing up. The turn runs in a task of its own and puts
  its frames in a queue with no bound; the response hands them on as the reader takes them.
  So the deadline (AI-TURN-4) covers the loop's own time only, a slow reader costs the turn
  none of it, and the loop's generators are closed on every exit. No async generator of a
  service may yield inside a timeout scope or a task group. The repository guard is an AST
  scan that recognizes `asyncio.timeout`,
  `asyncio.timeout_at`, and `asyncio.TaskGroup` under every spelling that names them:
  the module under its own name or an alias (`import asyncio as aio`), the function
  imported bare or under an alias (`from asyncio import timeout as t`), a walrus inside
  the `with`, and a name assigned from a scope call in the same function
  (`scope = asyncio.timeout_at(d)` then `async with scope:`); a yield inside a nested
  function is not counted against the enclosing scope (#1145). \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_start_turn`, `_run_turn`, `_send_events`, `_turn_frames`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant_stream_deadline.py` (`test_stalled_client_with_landed_tool_still_gets_one_done`, `test_stalled_client_with_no_tool_gets_one_timeout_error`); `services/ai-orchestrator/tests/test_assistant_turn_ends_once.py` (`test_a_slow_reader_does_not_hold_the_turn_up`); `tests/unit/test_no_yield_inside_cancel_scope.py` (`test_no_service_app_yields_inside_a_cancel_scope`)
- **AI-STREAM-6.** Any other exception, raised by the loop, by saving a finished turn (a
  database error, for example), or by saving one of AI-TURN-6, still ends the stream in
  exactly one frame: `error` `Assistant call failed`, with the turn's writes when there are
  any (AI-TURN-13), after a rollback, with the exception
  logged and never sent. An exception from the loop after a write landed, or may have,
  keeps the turn and
  ends in `done` with `incomplete: "ai_error"` (AI-TURN-6). \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_finish_turn`, `_read_failure`, `ASSISTANT_CALL_FAILED_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant_stream_terminal.py` (`test_unexpected_exception_mid_stream_ends_in_one_error_frame`, `test_unexpected_exception_rolls_back_and_next_turn_succeeds`, `test_unexpected_exception_after_a_landed_write_keeps_the_turn`, `test_persist_failure_after_a_finished_answer_ends_in_one_error_frame`, `test_failure_to_save_an_incomplete_turn_still_ends_in_one_error_frame`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_an_unnamed_exception_after_a_write_nobody_confirmed_keeps_the_turn`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_turn_that_cannot_be_saved_is_rolled_back_logged_and_told_as_failed`)
- **AI-STREAM-7.** The turn is saved before its `done` frame is sent, so a streamed
  `conversation_id` can continue on either route. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_turn_frames`, `_finish_turn`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_stream_persists_conversation`); `services/ai-orchestrator/tests/test_assistant_turn_ends_once.py` (`test_the_stream_carries_the_same_answer_the_turn_is_stored_with`)
- **AI-STREAM-8.** A turn whose reader left runs to its end and is recorded as any other
  turn: the same stored messages, the same tokens, the same log line, whatever step the
  reader left at (issue #2471, decided 2026-12-29). Only the frames stop. The buffered route
  behaves the same. The request ends with its turn, so the turn's database session and the
  server's shutdown (AI-TURN-12) both wait for it; until then the turn
  spends the caller's quota like one whose reader stayed. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_start_turn`, `_TurnStream`, `_end_of`) \
  Pinned by: `services/ai-orchestrator/tests/test_assistant_turn_ends_once.py` (`test_a_turn_whose_reader_left_is_recorded_as_any_other`, `test_a_reader_who_left_before_the_answer_began_leaves_a_whole_turn`); `tests/integration/test_ai_assistant_tools.py` (`test_turns_whose_reader_leaves_on_the_mock_are_stored_whole`)
- **AI-STREAM-9.** One person has at most `TURNS_PER_PERSON` (3) turns running in a
  process of the service, on both routes and in all conversations together, whether or not
  their readers are still there. One more question is refused before the database is
  read: 429 with `error` `too_many_turns` and `message` `The assistant is still
  answering your earlier questions. Wait until one of them has finished, then ask again.`
  A place is given back when its turn has ended, whatever ended it, or could not begin.
  The number is a constant, not a setting. Each process counts its own turns, so with two
  processes a person has at most 6; the image runs one. The bound is per person and is
  about the model's time: a running turn holds no database connection (AI-POOL-1), so any
  number of persons' turns leave the pool to the other requests. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_take_a_place`, `_give_the_place_back`, `_begin_turn`, `_start_turn`, `TURNS_PER_PERSON`, `TOO_MANY_TURNS_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_assistant_turns_of_one_conversation_live_pg.py` (`test_a_person_has_a_bounded_number_of_turns_running`, `test_of_questions_at_the_same_moment_only_the_free_places_begin`); `services/ai-orchestrator/tests/test_assistant_turn_ends_once.py` (`test_a_turn_whose_reader_left_is_recorded_as_any_other`, `test_a_turn_the_server_stops_is_ended_like_any_other`, `test_a_turn_whose_end_itself_fails_gives_its_place_back`, `test_a_turn_that_cannot_begin_gives_its_place_back`, `test_a_question_over_the_bound_is_refused_before_anything_is_read`)
- **AI-TOOL-1.** Seven read tools are always offered: `get_device`, `get_device_ports`,
  `get_device_current_config`, `list_device_config_history`, `find_path`,
  `get_device_config_schema`, and `list_executions_for_reservation`. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`TOOL_DEFINITIONS`, `get_active_tool_definitions`) \
  Pinned by: `services/ai-orchestrator/tests/test_write_tools.py` (`test_baseline_tool_count_unchanged`); `services/ai-orchestrator/tests/test_tools.py` (`test_tool_definitions_have_required_fields`, `test_get_device_config_schema_in_active_tool_set_unconditionally`)
- **AI-TOOL-2.** Every tool call runs with the caller's JWT (15 seconds per HTTP call), so
  the owning service's visibility and permission checks apply; the dispatcher never
  raises: an unknown tool, a refusal, an HTTP error, or any other exception becomes an
  `is_error` result the model can read. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`dispatch`, `_auth_headers`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools.py` (`test_dispatcher_forwards_bearer_token`, `test_dispatch_unknown_tool_returns_is_error`, `test_dispatcher_handles_httpx_failure`)
- **AI-TOOL-11.** A device-id argument (`device_id`, or `source_device_id` and
  `target_device_id` on `find_path`) must name one of the reservation's own devices, for
  read and write tools alike. The check runs at the dispatch boundary before the handler,
  so a device outside the reservation is refused with the tool error
  `<argument> is not a device of this reservation` and no call reaches inventory, cabling,
  or execution. The device list is reservations `GET /{id}` read with the caller's JWT
  once per turn, on the first call that carries a device argument; it fails closed: a
  non-200 answer, a transport error, or a body that is not JSON, is nested too deep to
  parse, does not carry the reservation's id, or has no list of UUIDs written as text
  under `device_ids` refuses every device-scoped call with `the reservation's device list could not be read`,
  and a failed read is retried on the next call rather than cached. A malformed id is
  refused by AI-TOOL-10 before the read; a call with no device argument (for example
  `list_executions_for_reservation` with no filter) reads nothing (issue #1054). \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`dispatch`, `_enforce_device_scope`, `_fetch_reservation_devices`, `DEVICE_ID_ARGUMENTS`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools_device_scope.py` (`test_every_device_id_property_is_scoped`, `test_a_device_outside_the_reservation_is_refused_before_any_downstream_call`, `test_a_device_of_the_reservation_reaches_the_handler`, `test_find_path_refuses_when_only_the_target_is_outside`, `test_the_device_list_is_read_with_the_callers_jwt_once_per_turn`, `test_an_unreadable_device_list_fails_closed`, `test_a_failed_device_list_read_is_retried_on_the_next_call`, `test_list_executions_without_a_device_filter_reads_no_device_list`, `test_a_refusal_is_logged_by_tool_and_argument_only`); `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_an_unreadable_device_list_refuses_the_call`, `test_a_device_id_sent_as_a_number_is_no_device_of_the_reservation`)
- **AI-TOOL-3.** A tool result is serialized to JSON and cut at
  `ASSISTANT_TOOL_RESULT_CHAR_CAP` characters with a `... [truncated: N chars omitted]`
  marker. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`dispatch`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools.py` (`test_tool_result_truncation`)
- **AI-TOOL-4.** `get_device` and `get_device_ports` drop every `field_data` key whose
  stored value is treated as password-typed (`herd_common.field_masking.keys_treated_as_password`,
  INV-RED-4 in `inventory.md`): a key the template marks as a password field or as a
  field whose type is missing or outside the known non-password types, and a key the
  template does not define as a field at all, except that on a dynamic template a key the
  template does not define is kept unless it equals a password field's key in another
  case (`herd_common.field_masking.any_case_match`: the same key under `str.upper` or
  under `str.casefold`, the comparison inventory and execution use). A row with no template id has every key dropped, on any template type; when the
  template cannot be read, `field_data` is emptied entirely. A template cannot be read
  when its request fails, or when its answer does not carry the id asked for or does not
  say which fields it defines: `sections` must be a list of at least one object
  (INV-TPL-4), each with a list of `fields`, each an object with a non-empty text `key`
  (`herd_common.field_masking.sections_name_their_fields`, INV-TPL-34 in `inventory.md`;
  issue #2249). An answer whose `sections` is missing, null, empty, or
  malformed is not one the tool can check fields against. `field_data` is emptied too when
  it is not an object. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_strip_password_fields`, `_template_fields`); `services/common/herd_common/field_masking.py` (`sections_name_their_fields`, `FIELDS_UNKNOWN`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools.py` (`test_get_device_strips_password_field_data`, `test_get_device_closed_by_default_when_template_unfetchable`, `test_get_device_ports_strips_passwords_using_port_template_cache`); `services/ai-orchestrator/tests/test_tools_untyped_field_keys.py` (`test_each_tool_drops_every_key_the_rule_names_and_keeps_typed_fields`, `test_against_main_each_tool_only_drops_more_and_keeps_typed_fields`, `test_a_row_with_no_template_id_has_every_key_dropped`, `test_a_recipe_attribute_either_fold_joins_to_a_password_key_is_dropped`, `test_a_field_whose_type_is_missing_or_unknown_is_dropped_like_a_password`); `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_a_template_that_cannot_be_read_empties_field_data`, `test_a_template_without_a_section_empties_field_data`, `test_a_row_that_cannot_be_checked_has_its_field_data_emptied`)
- **AI-TOOL-5.** `get_device_current_config` answers the configuration version last
  applied to the device: the version inventory's current-config pointer names, which
  only a successful real apply moves (`device-configuration.md`, CFG-VER-17), never the
  newest saved version as such (issue #2070; before, it read the newest version and its
  description called that the latest applied one). It is what HERD last pushed
  successfully, not a guarantee of what the device runs now: a failed apply can leave
  part of another version on it, and HERD does not see a change made on the device
  outside HERD. It reads inventory's listing (`limit=1`, a 404 there is the
  tool error `device <id> not found`) for `current_config_version_id` and `total`. A
  null pointer answers `{has_config: false, saved_versions: <total>, note}` with the
  fixed `NOT_APPLIED_NOTE` (`No configuration version has been applied to this device
  for real, so HERD does not know what configuration it runs. Any saved versions
  (saved_versions counts them) are drafts, not the device's configuration.`), and reads
  no version. A listing that is not JSON, is nested too deep to parse, is not an object, that has no pointer, whose pointer is
  neither null nor a UUID, or whose `total` is not a whole number of 0 or more beside a
  null pointer is the tool error `inventory did not say which configuration version was
  last applied to the device`, never read as the newest version. Otherwise it reads the version the
  pointer names; a 404 there is the tool error `the configuration version <id> last
  applied to the device could not be found`, and any other failure, inventory unreachable
  included, is AI-TOOL-2's `is_error` result. The detail is answered with
  `has_config: true`, masked as AI-TOOL-12 says: the configuration payload and every
  other field of the version (its `description` included), never the payload as
  inventory stores it (issue #1464); a withheld detail takes its metadata from the
  listing's first item only when that item is the same version. The tool's description
  says it answers the version the last successful real apply pushed, which is not
  always the newest saved one, and that a failed apply or a change made outside HERD
  can leave the device running something else. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_get_device_current_config`, `_config_version_result`, `_is_uuid_text`, `NOT_APPLIED_NOTE`, `CURRENT_VERSION_UNKNOWN_ERROR`, `CURRENT_VERSION_GONE_ERROR`, `TOOL_DEFINITIONS`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools.py` (`test_get_device_current_config_two_hop_returns_payload`, `test_get_device_current_config_answers_the_applied_version_not_the_newest`, `test_get_device_current_config_no_versions_returns_has_config_false`, `test_get_device_current_config_never_offers_a_saved_version_as_applied`, `test_get_device_current_config_refuses_a_listing_that_does_not_say`, `test_get_device_current_config_pointer_to_a_version_that_is_gone`, `test_get_device_current_config_device_the_user_cannot_see`, `test_get_device_current_config_inventory_unreachable`, `test_get_device_current_config_description_matches_the_behavior`); `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_an_unreadable_listing_does_not_say_what_was_applied`); `services/ai-orchestrator/tests/test_tools_credential_masking.py` (`test_current_config_masks_every_in_repo_driver_shape`, `test_current_config_masks_keyed_nested_and_multiline_values`, `test_current_config_masks_every_field_of_the_version_not_only_config`, `test_current_config_without_credentials_is_returned_whole_and_marked_false`, `test_withheld_detail_never_takes_the_metadata_of_another_listed_version`)
- **AI-TOOL-6.** `list_device_config_history` takes `limit` 1 to 50, default 10, and
  answers `{items, current_config_version_id, redacted}`: inventory's listing items,
  newest first, each masked as AI-TOOL-12 says, and the id of the version the device
  runs (CFG-VER-17, issue #2070), relayed when inventory answers it as null or a UUID
  and left out otherwise, never turned into a null. Inventory's listing carries version
  metadata only (no payload, no diff); an item that ever carries more is masked whole
  the same way. A listing that is not an object holding a list under `items` cannot be
  read (AI-TOOL-18); a missing list is never an empty history. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_list_device_config_history`, `_is_uuid_text`, `_mask_items`, `_mark_masked`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools.py` (`test_list_device_config_history_passes_limit`, `test_list_device_config_history_rejects_bad_limit`, `test_list_device_config_history_relays_only_a_pointer_it_can_read`); `services/ai-orchestrator/tests/test_tools_credential_masking.py` (`test_history_masks_every_item`, `test_history_without_credentials_is_returned_whole_and_marked_false`, `test_history_refuses_a_listing_of_an_unexpected_shape`); `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_a_read_that_cannot_be_used_is_one_fixed_sentence`)
- **AI-TOOL-7.** `get_device_config_schema` answers the driver's published schema
  (`source: driver`) through inventory's config-schema proxy when there is one, else the
  connection type's registry schema (`registry`), else `schema: null` (`none`); any proxy
  failure, a body that cannot be used included, falls back to the registry, and answers
  are cached per turn. A null `template_id` or `connection_type` is an answer (`none`); a
  missing or mistyped one cannot be read (AI-TOOL-18, issue #2249). \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_get_device_config_schema`, `_fetch_published_schema_for_driver`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools.py` (`test_get_device_config_schema_returns_driver_published_schema`, `test_get_device_config_schema_falls_back_to_registry_when_source_not_driver`, `test_get_device_config_schema_falls_back_to_registry_when_proxy_errors`, `test_get_device_config_schema_null_schema_for_unregistered_connection_type`, `test_get_device_config_schema_caches_per_dispatcher`); `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_an_unreadable_published_schema_is_the_built_in_one`, `test_a_driver_id_that_is_no_uuid_asks_for_no_schema`, `test_a_template_with_no_driver_is_an_answer`, `test_a_read_that_cannot_be_used_is_one_fixed_sentence`)
- **AI-TOOL-8.** `list_executions_for_reservation` always queries execution `GET /runs`
  for the route's reservation id, which the model cannot supply; it accepts `device_id`,
  `status`, and `limit` 1 to 100 (default 20), and maps a 403 to a plain tool error.
  Each run row is masked as AI-TOOL-12 says (issue #1464): its `input_params` (whose
  `method_kwargs` execution stores masked since CFG-EXEC-8, but not on a row written
  before it) and `error` field by field, and its `output`, the JSON text of what the
  driver returned (for `frr_mgmt`, the command list it applied or attempted and the
  device's echo; for a Hypervisor recipe, its `field_data` by the template's field types,
  DYN-CTX-6 in `dynamic-resources.md`), masked as a structure by the mask's JSON-in-a-string rule and
  written back as JSON text, or line by line when it is not JSON or is over 256 KiB.
  The masked rows are then named as AI-TOOL-17 says.
  An answer that is not an object holding a list under `items` cannot be read
  (AI-TOOL-18). \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_list_executions_for_reservation`, `_mask_record`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools.py` (`test_list_executions_schema_has_no_reservation_id_property`, `test_list_executions_injects_reservation_id_ignoring_model_input`, `test_list_executions_forwards_device_id_and_status_filters`, `test_list_executions_translates_403_to_friendly_tool_error`); `services/ai-orchestrator/tests/test_tools_credential_masking.py` (`test_run_list_masks_arguments_output_and_error`, `test_run_output_that_is_not_json_is_masked_line_by_line`, `test_run_list_passes_on_a_recipe_runs_output_as_the_run_stores_it`, `test_run_list_without_credentials_is_returned_whole_and_marked_false`, `test_run_list_refuses_an_answer_of_an_unexpected_shape`); `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_a_read_that_cannot_be_used_is_one_fixed_sentence`)
- **AI-TOOL-9.** `find_path` calls cabling `POST /pathfind` and maps a 404 to a tool
  error; each hop of the answer is named as AI-TOOL-16 says. An answer without a boolean
  `reachable`, a whole-number `hop_count`, and `paths` as a list of lists of objects
  cannot be read (AI-TOOL-18, issue #2249). \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_find_path`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools.py` (`test_find_path_posts_both_uuids`); `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_a_read_that_cannot_be_used_is_one_fixed_sentence`)
- **AI-TOOL-10.** A device or version argument that is missing or not a UUID is refused as
  a tool error before any HTTP call. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_require_uuid`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools.py` (`test_get_device_rejects_non_uuid_arg`)
- **AI-TOOL-12.** No value that the credential mask recognizes, from a stored device
  configuration or from an execution run that carries one, reaches a tool result, and
  so none reaches the provider or `assistant_messages.content_blocks` (issue #1464); a
  value the mask does not recognize (the limits in section 13: an unrecognized key
  name, free text with no keyword before it, a secret on the line after its keyword)
  is sent. The three tools that relay such text (`get_device_current_config`,
  `list_device_config_history`, `list_executions_for_reservation`) mask it with
  `redact_config`, the mask of CFG-EXEC-8 (`device-configuration.md`): a value under a
  credential-named key, JSON held in a string as a structure, and in any other string a
  URL password and the rest of a line after a credential keyword become `[redacted]`.
  Each result carries `redacted`, true when anything was masked or left out, and when
  it is true a fixed `note` (`REDACTED_NOTE`) telling the model that `[redacted]` is not
  the stored text and must not be copied into a configuration. The marker keys
  (`has_config`, `redacted`, `note`, `withheld`, `config_withheld`) are the tool's own:
  every one the stored record or upstream envelope carried is removed and the tool
  writes its own, every time, FIRST in the result, so the char cap of AI-TOOL-3 never
  cuts them off (`_with_markers`). Masking fails closed, the way AI-TOOL-4 empties `field_data`: a version detail
  whose `config` is not an object, that does not carry the id asked for, that is not JSON or is nested too deep to parse, or whose
  masking raises is answered
  with its masked metadata (the listing's item for the same version when the detail is
  not an object), no
  `config`, `config_withheld: true`, and `CONFIG_WITHHELD_NOTE`, or with the version id
  alone when the metadata cannot be masked either; a history item or run row that is not
  an object or whose masking raises is left out and counted in `withheld`, with
  `ITEMS_WITHHELD_NOTE`. Nothing is ever passed through unmasked. The other tools relay
  no stored configuration; section 13 lists what each sends and the mask's limits. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_mask_record`, `_mask_items`, `_mark_masked`, `_with_markers`, `_MARKER_KEYS`, `_config_version_result`, `_withheld_version_result`, `REDACTED_NOTE`, `CONFIG_WITHHELD_NOTE`, `ITEMS_WITHHELD_NOTE`); `services/common/herd_common/config_redaction.py` (`redact_config`, `redact_command_text`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools_credential_masking.py` (`test_current_config_masks_every_in_repo_driver_shape`, `test_current_config_masks_the_shapes_the_review_found_leaking`, `test_run_output_holding_escaped_text_is_masked`, `test_current_config_marker_cannot_be_overwritten_by_the_stored_record`, `test_current_config_markers_are_always_the_tools_own`, `test_run_list_envelope_cannot_set_a_marker`, `test_withheld_version_markers_replace_the_stored_ones`, `test_current_config_withholds_a_payload_that_is_not_an_object`, `test_current_config_withholds_a_detail_that_is_not_an_object`, `test_withheld_detail_never_takes_the_metadata_of_another_listed_version`, `test_current_config_withholds_when_masking_the_payload_fails`, `test_current_config_keeps_only_the_id_when_nothing_can_be_masked`, `test_history_leaves_out_an_item_it_cannot_mask`, `test_history_leaves_out_an_item_whose_masking_fails`, `test_run_list_leaves_out_a_row_it_cannot_mask`, `test_run_list_leaves_out_a_row_whose_masking_fails`); `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_an_unreadable_version_is_the_withheld_result`); `services/ai-orchestrator/tests/test_assistant_credential_masking_route.py` (`test_no_stored_credential_reaches_the_provider_or_the_stored_conversation`)
- **AI-TOOL-13.** A conversation's stored tool results are masked again each time the
  conversation is loaded for a provider call, so a conversation stored before
  AI-TOOL-12 never resends an unmasked configuration or run output (issue #1464). Each
  stored `tool_result` block is matched to its tool by the `tool_use` block of the same
  id in the assistant message right before the result's message, the call it answers
  (a provider can reuse a call id in a later reply, and that later call names no
  earlier result's tool); its content (a serialized tool result) goes through
  `redact_config`, which masks JSON as a structure and other text, such as a result the char cap cut, line by line;
  content that is not text, or whose masking raises, is replaced by
  `{"withheld": true, "note": REPLAY_WITHHELD_NOTE}`. A result of `search_docs` or
  `read_doc` is resent as stored (operator-approved reference text, never device data;
  the line rule would cut every manual line that mentions a password), and an
  unmatched result is masked. Text blocks, the user's and the assistant's, are resent
  as stored: masking prose would cut ordinary chat at every mention of a password, so
  an assistant turn written before issue #1464 that quoted a credential is resent
  (section 13). The stored rows are never changed. \
  Enforced in: `services/ai-orchestrator/app/services/conversation_repo.py` (`load_messages`, `_mask_replayed_tool_results`); `services/ai-orchestrator/app/services/tools.py` (`mask_replayed_tool_result`, `REPLAY_WITHHELD_NOTE`) \
  Pinned by: `services/ai-orchestrator/tests/test_assistant_credential_masking_route.py` (`test_a_conversation_stored_before_masking_is_masked_when_it_is_resent`, `test_a_reused_call_id_does_not_resend_an_earlier_config_unmasked`); `services/ai-orchestrator/tests/test_tools_credential_masking.py` (`test_a_replayed_result_is_masked_as_a_structure_or_as_text`, `test_a_cut_replayed_result_is_masked_through_its_escapes`, `test_a_replayed_documentation_result_is_resent_as_stored`, `test_a_replayed_result_that_is_not_text_is_withheld`, `test_a_replayed_result_whose_masking_fails_is_withheld`, `test_a_reused_call_id_matches_each_result_to_the_call_right_before_it`, `test_a_history_without_reused_ids_replays_as_each_result_is_masked_alone`, `test_a_call_that_is_not_right_before_its_result_does_not_match_it`)
- **AI-TOOL-14.** A tool call with an argument nested deeper than `JSON_OBJECT_MAX_DEPTH`
  (63) levels, the argument itself level 1 and objects and arrays alike counted (the
  input holding the arguments nested deeper than 64 levels), is refused at dispatch,
  before the device-scope check of AI-TOOL-11 reads it and before any handler runs,
  with the tool error `an argument of <tool> is nested deeper than 63 levels; call it
  again with a flatter value`, which names only the tool and the bound; the write and
  documentation gates and the unknown-tool refusal are judged first, so the name in it
  is always one of HERD's tools. An argument at the bound runs: a `config_payload` of
  63 levels, which inventory takes as a configuration version's `config` (INV-COL-7),
  reaches inventory whole. Its `tool_calls` entry carries the refusal as `error` and an
  empty argument summary. Wherever the turn keeps the call, the history resent to the
  provider in the same turn and the stored `ASSISTANT` message, its input is replaced by
  `{"withheld": true, "note": TOOL_INPUT_WITHHELD_NOTE}` with its id and name kept; one
  test, `tool_input_too_deep`, decides both the refusal and the placeholder, so a call
  that ran is never kept withheld and a refused one never kept whole. The placeholder
  holds for a call in every reply the loop dispatches; a reply that ends the loop, the
  closing reply after the iteration cap included, keeps no tool call at any depth
  (AI-LOOP-9). A call kept under the placeholder still pairs with its result, so the
  stored turn replays to either provider. The turn is stored and answers as any other (issue
  #1914; before, a call past about 490 levels made saving the turn raise, the buffered
  route answered 500 and the streaming route an `error` frame, and the turn, with the
  record of any write that had landed, was lost). The write itself never fails on
  depth: a tool_use block the same test holds that reaches it anyway is stored with the
  same placeholder and logs one WARNING, `ai_tool_input_withheld_at_persistence`. A
  call nested deeper than a provider's SDK can read never reaches dispatch: the
  Anthropic provider's stream fails on a tool call nested past about 200 levels, the
  input itself level 1 (201 parses), and a buffered Anthropic response nested past the
  JSON parser's limit, about 10000 levels, fails to parse; either is a failed provider
  call (`AIError`), answered by the error rules of AI-TURN-5 and AI-TURN-6 or AI-STREAM-4:
  rolled back with no side effect, or kept as an incomplete turn when a write had landed.
  An OpenAI-compatible call whose arguments nest past that limit is read as no arguments
  (`{}`, logged as `openai_tool_arguments_malformed` with `error_kind`
  `RecursionError`) and dispatched as such. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`dispatch`, `tool_input_too_deep`, `TOOL_INPUT_MAX_DEPTH`, `tool_input_too_deep_refusal`, `withhold_deep_tool_inputs`, `TOOL_INPUT_WITHHELD_NOTE`); `services/ai-orchestrator/app/services/providers/openai_provider.py` (`_safe_json_loads`); `services/ai-orchestrator/app/services/ai_client.py` (`_dispatch_calls`); `services/ai-orchestrator/app/services/conversation_repo.py` (`_blocks_to_json`); `services/common/herd_common/json_depth.py` (`nested_deeper_than`, `JSON_OBJECT_MAX_DEPTH`) \
  Pinned by: `services/ai-orchestrator/tests/test_tool_input_depth.py` (`test_an_input_at_the_bound_reaches_the_handler`, `test_an_input_past_the_bound_is_refused_before_the_scope_check_and_handler`, `test_the_dispatcher_refuses_exactly_the_calls_kept_withheld`, `test_a_deep_input_to_an_unknown_tool_keeps_the_unknown_tool_refusal`, `test_a_deep_input_to_a_disabled_write_tool_is_summarized_as_nothing`, `test_an_input_at_the_bound_is_kept_as_sent`, `test_an_input_past_the_bound_is_kept_as_the_placeholder`, `test_persistence_stores_a_deep_input_as_the_placeholder_and_says_so`, `test_persistence_stores_an_input_at_the_bound_as_sent_without_a_warning`, `test_a_final_reply_holding_a_deep_tool_call_keeps_no_call`, `test_the_forced_closing_reply_holding_a_deep_tool_call_keeps_no_call`); `services/ai-orchestrator/tests/test_assistant_deep_tool_input_route.py` (`test_buffered_route_refuses_a_deep_call_and_stores_the_turn`, `test_buffered_route_runs_a_call_at_the_bound`, `test_streaming_route_refuses_a_deep_call_and_ends_in_done`, `test_a_config_payload_at_the_bound_reaches_inventory_whole`, `test_a_config_payload_past_the_bound_is_refused_with_no_request`, `test_the_stored_turn_replays_to_each_provider`); `services/ai-orchestrator/tests/test_openai_provider.py` (`test_safe_json_loads_arguments_past_the_parsers_depth_limit_are_empty`); `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_stack_twin_the_deep_script_is_refused_at_dispatch`); `tests/integration/test_ai_assistant_tools.py` (`test_assistant_refuses_a_tool_call_nested_too_deep_on_the_mock`)
- **AI-TOOL-15.** No tool result carries a template icon, or a string value that is
  itself an inline image (one that begins with `data:image/`), to the model (issue
  #2088). `dispatch` takes them out of every result, of every tool,
  before it is serialized and cut at the char cap of AI-TOOL-3, so an icon never costs
  a record the fields after it: every object key `template_icon` (inventory's name
  for a device's and a port's template icon, `INLINE_IMAGE_KEYS`) is left out at any
  depth, and every string value that is an inline image, a `data:image/` URL in any
  case after any leading whitespace, becomes `[inline image omitted]`
  (`INLINE_IMAGE_PLACEHOLDER`) at any depth and under any key, a field's or a
  configuration's included; a string that holds such a URL after other text (a markdown
  note, an HTML or CSS snippet, prose that mentions it) is kept whole, so the rule does
  not remove an image embedded in a longer string. No tool
  answers a template record. A stored result is resent without them too
  (`_replayed_without_inline_images`, after AI-TOOL-13's masking): JSON goes through
  the same rule and is written again only when that changed it, and text that is not
  JSON (a result the cap cut) has each `data:image/` run inside a JSON string replaced
  by the placeholder, while the `template_icon` key itself stays in such cut text. A documentation tool's stored result is resent as stored, as AI-TOOL-13 says.
  `propose_config_change` refuses a payload holding the placeholder, before any call,
  with the tool error `config_payload contains [inline image omitted], a placeholder
  from a tool result, not the device's real text; leave out every line or key that
  holds it, and tell the user the image will be missing from the new version`
  (`INLINE_IMAGE_MARKER_REFUSAL`). Before, `get_device` and
  `get_device_ports` sent the record whole, and an uploaded icon longer than the cap
  left the device's `field_data` out of the result. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`dispatch`, `without_inline_images`, `_is_inline_image`, `_replayed_without_inline_images`, `mask_replayed_tool_result`, `INLINE_IMAGE_KEYS`, `INLINE_IMAGE_PLACEHOLDER`, `INLINE_IMAGE_MARKER_REFUSAL`, `_tool_propose_config_change`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools_inline_images.py` (`test_a_device_whose_icon_is_longer_than_the_cap_keeps_every_field`, `test_ports_on_one_template_with_a_large_icon_keep_every_field`, `test_a_short_icon_is_left_out_too`, `test_an_inline_image_under_any_key_and_at_any_depth_becomes_the_placeholder`, `test_text_that_only_mentions_an_image_is_kept`, `test_only_the_icon_key_is_left_out_and_order_is_kept`, `test_every_device_tool_is_covered_by_the_sweep`, `test_no_tool_result_carries_an_icon_or_an_inline_image`, `test_a_stored_result_is_resent_without_its_icon_or_image`, `test_a_stored_result_with_no_image_is_resent_as_stored`, `test_a_stored_result_the_cap_cut_inside_an_image_is_resent_without_it`, `test_a_cut_stored_result_keeps_the_text_after_an_svg_image`, `test_propose_config_change_refuses_a_payload_holding_the_placeholder`)
- **AI-TOOL-16.** The model is handed a device's name wherever it is handed the id of a
  device the person asking may read (issue #2149). `find_path` names each hop of
  cabling's answer: every hop that carries a device id gains `device_name`, read with
  ONE `POST /devices/batch` of the distinct hop ids, sent with the caller's own JWT
  and never the internal token (`inventory_client.fetch_devices_batch`), so inventory
  applies that person's visibility (INV-BATCH-3, INV-BATCH-4) and names only devices
  they could read one by one; a hop cabling redacted for them (`hidden` true, no id,
  TOPO-PATH-9) is never asked about. One read per call, whatever the hop count, of at
  most 500 ids (inventory's cap, INV-BATCH-1; the ids past it would be cut by the char
  cap of AI-TOOL-3 anyway), and none when no hop carries an id. The read has its own
  timeout, `PATH_NAMES_TIMEOUT_SECONDS` (5 seconds), not the 15 seconds of the tool's
  other reads. A visible hop keeps its `device_id`, ports, and `hidden`, with
  `device_name` beside its id. A hop marked `hidden` carries nothing of the device:
  its `device_id`, `port_in`, and `port_out` are null whatever cabling sent, and it
  is never named, even when the same device is named on another path of the answer.
  A hop with no name carries `device_name` null and `device_description`: `a device
  you cannot see` (`HIDDEN_HOP_DESCRIPTION`) for a hidden hop, and `a device HERD could
  not name` (`UNNAMED_HOP_DESCRIPTION`) for a hop the read left out, a hop whose id is
  not a UUID, an item whose `name` is not a non-blank string, and every hop when the
  read fails; an item for an id the read did not ask about names nothing. Ids are asked
  about and matched in their lower-case spelling, and `device_name` and
  `device_description` are the tool's own: any that cabling's hop carried is dropped.
  The read is not needed to answer the path, so it fails open, the way
  `get_device_config_schema`'s published-schema read does (AI-TOOL-7): a transport
  error (a timeout included), a non-2xx answer (a 503 from inventory's visibility
  lookup included), a body that is not an object holding a list under `items`, or the
  helper's own refusal (a `ValueError`, which the ids find_path sends never draw) is
  logged once as `ai_tool_path_names_unavailable` with the error's class, status, and
  fixed reason only, and the call answers the path with every hop described in words,
  not an error; an id is never written where a name goes. A name
  is data inside the tool result, which the system prompt tells the model to treat as
  untrusted data, as it does the seed. The tool's description tells the model to call
  each hop by `device_name` or `device_description`, not by `device_id` unless the
  person asks for that id, and that a hidden hop has no id. The assistant's base
  system prompt, in every combination of its sections, tells it to call every device
  by its name (the seed's or a tool result's) or by the words a result gives for a
  nameless one, and not to write an id (of a device, the reservation, a topology, a
  user, a configuration version, a run, or a port's id; port names are names) in a
  reply unless the person asks for that id, and then only the id they asked for,
  beside the thing's name; a hidden hop has no id to give, so even then it is the
  words. It names the topology, a driver, and a run's people the same way (AI-CONV-2,
  AI-TOOL-17). The run list names its rows as AI-TOOL-17 says. The other tools that hand
  the model a device id hand it ids of the reservation's own devices, which the seed
  names (AI-TOOL-11), or carry the name beside the id themselves (`get_device`'s
  template, driver, creator, and last editor, `get_device_ports`' template, a
  configuration version's `author_name`). Section 13 lists the ids still handed over
  without a name. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_find_path`, `_name_path_hops`, `_named_hop`, `_read_device_names`, `_log_name_lookup_failure`, `HIDDEN_HOP_DESCRIPTION`, `UNNAMED_HOP_DESCRIPTION`, `PATH_NAMES_TIMEOUT_SECONDS`, `TOOL_DEFINITIONS`); `services/ai-orchestrator/app/services/inventory_client.py` (`fetch_devices_batch`, `DEVICE_BATCH_MAX_IDS`, `NOT_A_DEVICE_ID`, `TOO_MANY_DEVICE_IDS`); `services/ai-orchestrator/app/services/ai_client.py` (`RESERVATION_ASSISTANT_TOOL_SYSTEM_PROMPT`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools_path_names.py` (`test_each_hop_is_named_for_exactly_the_callers_reach`, `test_a_named_hop_keeps_its_id_and_ports_and_a_hidden_hop_stays_redacted`, `test_a_failed_name_read_answers_the_path_without_names`, `test_an_item_without_a_usable_name_names_nothing`, `test_a_hop_marked_hidden_is_never_asked_about_even_with_an_id`, `test_a_hop_whose_id_is_not_a_uuid_is_not_asked_about`, `test_the_tools_own_name_keys_replace_any_cabling_sent`, `test_an_answer_naming_an_id_the_read_did_not_ask_about_names_no_hop`, `test_nothing_to_name_reads_nothing_and_answers_as_cabling_sent`, `test_a_path_with_many_hops_is_named_in_one_read_of_at_most_the_batch_cap`, `test_the_tool_description_asks_for_names_not_ids`, `test_every_assistant_prompt_asks_for_names_and_an_id_only_when_asked`, `test_a_device_visible_on_one_path_and_hidden_on_another_is_named_only_where_visible`, `test_the_name_read_has_its_own_timeout`, `test_a_name_read_past_its_timeout_answers_the_path_without_names`, `test_a_name_read_the_helper_refuses_answers_the_path_without_names`); `services/ai-orchestrator/tests/test_fetch_devices_batch.py` (`test_more_than_the_cap_is_refused_before_any_request`, `test_the_cap_itself_is_one_request_within_the_stated_body_bound`, `test_an_id_that_is_not_a_uuid_is_refused_before_any_request`, `test_each_id_is_sent_in_its_canonical_form`, `test_no_ids_send_no_request`, `test_the_request_takes_the_callers_timeout_or_the_clients_default`); `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_stack_twin_the_path_script_names_each_hop_the_caller_may_read`); `tests/integration/test_ai_assistant_path_names.py` (`test_the_assistant_names_each_hop_the_asker_may_read_and_no_other`)
- **AI-TOOL-17.** Each run `list_executions_for_reservation` answers carries a name, or
  fixed words, beside its `device_id`, `driver_id`, `user_id`, and non-null `retried_by`
  (issue #2178); the ids inside its `input_params` stay as they are (section 13).
  Every id and every other field stays as execution sent it and AI-TOOL-8 masked it; the
  names are added after the masking, each right after its id, and are the tool's own keys:
  any of them the row carried is dropped. A `<thing>_name` that is null comes with a
  `<thing>_description`:

  | Id | Name | Read, with the caller's own JWT | Words when there is no name |
  |---|---|---|---|
  | `device_id` | `device_name` | one `POST /devices/batch` of the distinct ids of the answer (`fetch_devices_batch`, INV-BATCH-3), so only devices the caller may see are named | `a device HERD could not name` |
  | `device_id` of a run whose `initiator` is `dynamic_instance`, which is a hypervisor's id (CFG-RUN-10) | `device_name` | one `GET /hypervisors/{id}` per distinct id, which inventory answers to admins only | `the hypervisor HERD runs the dynamic instance on`, given beside a name too, to say what the id is |
  | `driver_id` | `driver_name` | one `GET /drivers/{id}` per distinct id, which inventory answers to any signed-in user | `a driver HERD could not name` |
  | `user_id` | `user_name`, only when it is the asker's own id: the `username` of their token | none | by who it is, below |
  | `retried_by`, when it is not null | `retried_by_name`, only when it is the asker's own id | none | `an administrator`, since only an admin can retry a run (CFG-RUN-5) |

  A run names only the asker, from their own token, and anybody else who ran or retried it
  is described in words, whatever the asker's role: `user_description` says
  `another user`. This is the project lead's decision for now, and the owner may reverse
  it. Naming anyone else would take a read of that person by id, which ai-orchestrator
  does not make today, and the owner's rule is to keep names narrow. It does not mean the
  name is nowhere to be read: other surfaces show people's names under their own rules,
  unchanged by this one (the reservation calendar's `owner_name`, RES-CAL-1 and RES-CAL-3;
  a device's creator and last editor; a configuration version's `author_name`). The nil id
  HERD's own runs are written under is `HERD's wiring system` when the run's `initiator`
  is `wiring`, `HERD's health poll` when it is `health_poll`, and
  `HERD itself, not a person` otherwise (a retry of such a run keeps its user). An asker
  whose token carries no username is `the person asking`, and an id that is not a UUID is
  `a user HERD could not name`. The asker is known from the claims of the token the
  request carried, which both routes hand the dispatcher. A driver has no batch route, so
  distinct drivers are read one by one, 8 at a time, and the tool's limit of 100 runs is
  the most a call can ask for; a list with no runs reads nothing. All name reads of a call
  run at the same time and have 5 seconds together (`RUN_NAMES_TIMEOUT_SECONDS`). None is
  needed to answer the runs, so each fails open by itself: a transport error, a timeout, a
  non-2xx answer other than a 403 or 404 on a driver or hypervisor (the record is not the
  caller's to read, or is gone), or a body of the wrong shape is logged once per kind of
  read as `ai_tool_run_names_unavailable` with the first error's class, status, and fixed
  reason only, its ids are described in words, the other reads still name, and the call is
  not an error; when the 5 seconds run out, the names that had arrived are kept and one
  line with the class `TimeoutError` and `names_of` `all` is logged, and a kind of read
  that had not finished logs no line of its own, whatever reads of it had failed. A record
  without a non-blank `name`, or one for an id that was not asked for, names nothing. The
  names are data inside the tool result, which the system prompt tells the model to treat
  as untrusted. The tool's description and the base system prompt tell the model to use
  these names or words, not the ids unless the person asks for one. The names make a row
  longer, so fewer whole runs fit under `ASSISTANT_TOOL_RESULT_CHAR_CAP`; as before, the
  cut (AI-TOOL-3) drops the oldest runs, since execution lists the newest first, and can
  land inside a row. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_list_executions_for_reservation`, `_name_run_rows`, `_read_device_names`, `_read_names_by_id`, `_named_run`, `_run_user`, `_on_hypervisor`, `_usable_name`, `_log_name_lookup_failure`, `_RUN_NAME_KEYS`, `_HERD_RUN_USERS`, `RUN_NAMES_TIMEOUT_SECONDS`, `HYPERVISOR_DESCRIPTION`, `UNNAMED_DRIVER_DESCRIPTION`, `OTHER_USER_DESCRIPTION`, `OTHER_ADMIN_DESCRIPTION`, `TOOL_DEFINITIONS`); `services/ai-orchestrator/app/routes/reservation_assistant.py` (`reservation_assistant`, `reservation_assistant_stream`); `services/ai-orchestrator/app/services/ai_client.py` (`RESERVATION_ASSISTANT_TOOL_SYSTEM_PROMPT`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools_run_names.py` (`test_each_run_is_named_for_exactly_the_callers_reach`, `test_a_run_keeps_every_field_and_each_name_follows_its_id`, `test_the_name_reads_are_few_and_carry_the_callers_own_token`, `test_no_runs_read_no_names`, `test_a_failed_name_read_costs_its_own_names_only`, `test_one_failed_driver_read_leaves_the_other_drivers_named`, `test_a_record_that_is_not_the_callers_to_read_is_no_failure`, `test_the_name_reads_together_are_bounded_and_keep_what_had_answered`, `test_a_runs_user_is_the_asker_or_words`, `test_who_retried_a_run_is_the_asker_or_an_administrator`, `test_an_id_is_matched_in_any_spelling_a_uuid_has`, `test_an_asker_whose_token_carries_no_name_is_described`, `test_a_record_without_a_usable_name_of_its_own_names_nothing`, `test_the_tools_own_name_keys_replace_any_execution_sent`, `test_a_name_is_data_inside_the_result_and_never_a_field_of_its_own`, `test_many_distinct_drivers_are_read_once_each_and_a_few_at_a_time`, `test_the_tool_description_asks_for_names_not_ids`); `services/ai-orchestrator/tests/test_assistant_run_names_route.py` (`test_the_askers_own_run_is_named_from_their_token`); `services/ai-orchestrator/tests/test_tools_path_names.py` (`test_every_assistant_prompt_asks_for_names_and_an_id_only_when_asked`); `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_stack_twin_the_runs_script_names_each_run_as_the_caller_may_read_it`); `tests/integration/test_ai_assistant_run_names.py` (`test_the_assistant_names_a_wiring_runs_switch_driver_and_the_topology`)
- **AI-TOOL-18.** Every body a tool reads from another HERD service goes through
  `herd_common.upstream_body.read_json_body` with the top-level type its route answers, and
  the reading function checks the fields it uses (issue #2249). A body that cannot be used
  is never read as an empty list, an empty record, or "not found". Unless a rule above
  names another outcome (AI-TOOL-4, AI-TOOL-5, AI-TOOL-7, AI-TOOL-11, AI-TOOL-12, AI-TOOL-16,
  AI-TOOL-17) or the tool is a write (AI-WRITE-2, AI-WRITE-5, AI-WRITE-6), the call is a tool
  error in one fixed sentence that names the tool and the reader's fixed reason:
  `<tool> could not read what another HERD service answered (<reason>); what was asked is
  not known, so never report it as empty, missing, or not found`. A record a
  tool asks for by id (the reservation, a device, a template, a configuration version)
  must carry that id, and a device's ports are a list of objects. The log lines
  carry the reason, never the body or a decoder's text. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`dispatch`, `UNREADABLE_ANSWER_ERROR`, `_fetch_device`, `_tool_get_device_ports`, `_log_tool_failure`, `_log_unread_answer`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_every_tool_works_on_the_answers_the_services_send`, `test_the_table_names_every_tool`, `test_a_read_that_cannot_be_used_is_one_fixed_sentence`); `services/ai-orchestrator/tests/test_assistant_unreadable_answers_route.py` (`test_a_read_that_cannot_be_used_reaches_the_model_as_fixed_text`); `tests/unit/test_upstream_json_reads.py` (`test_a_peers_json_is_read_only_through_the_shared_helper`)
- **AI-WRITE-1.** `propose_config_change` and `schedule_config_apply` are offered only when
  `AI_WRITE_TOOLS_ENABLED` is set, and a call to either while it is off is refused at
  dispatch (`write tools are disabled`) even if the model names it; read tools are
  unaffected. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`get_active_tool_definitions`, `dispatch`, `WRITE_TOOL_NAMES`) \
  Pinned by: `services/ai-orchestrator/tests/test_write_tools.py` (`test_get_active_tool_definitions_flag_off_omits_write_tools`, `test_get_active_tool_definitions_flag_on_includes_write_tools`, `test_propose_config_change_blocked_when_flag_off`, `test_schedule_config_apply_blocked_when_flag_off`, `test_read_only_tool_dispatches_when_flag_off`)
- **AI-WRITE-2.** `propose_config_change` refuses a payload containing any of the
  template's password field keys at any depth (keys are compared with `any_case_match`;
  a key that matches is refused also when the template defines it as a field of another
  type), and refuses, with no write request, when it
  cannot read the template it checks the fields against (AI-TOOL-4 says when, an answer whose
  `sections` is missing, null, empty, or malformed among them; the device's answer must name
  the template) with `could not load device template; refusing to write`, or when the
  device has none with `the device has no template to check the payload against; refusing to
  write`; otherwise it creates a config version through inventory with the
  description cut to 500 characters. A 422 comes back as a soft
  `{validation: errors, detail}` result, its `detail` as AI-WRITE-6 says, and a 403 as a
  tool error; success is recorded as the call's side effect (AI-WRITE-8). \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_propose_config_change`, `_password_keys_of_device`, `_flatten_password_keys_present`); `services/common/herd_common/field_masking.py` (`sections_name_their_fields`) \
  Pinned by: `services/ai-orchestrator/tests/test_write_tools.py` (`test_propose_config_change_success`, `test_propose_config_change_password_field_rejected`, `test_propose_config_change_403_becomes_tool_error`, `test_propose_config_change_422_returns_soft_validation_errors`, `test_propose_config_change_success_records_one_config_version_side_effect`, `test_propose_config_change_failure_records_no_side_effect`, `test_flatten_password_keys_finds_nested`); `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_no_write_without_a_template_to_check_the_fields_against`, `test_a_template_without_a_section_refuses_with_no_write_request`, `test_no_write_when_the_device_does_not_name_its_template`, `test_no_write_for_a_device_without_a_template`, `test_a_template_that_was_read_and_refuses_nothing_lets_the_write_through`, `test_a_payload_key_is_compared_without_regard_to_case`, `test_a_payload_key_that_differs_by_more_than_case_is_written`); `services/ai-orchestrator/tests/test_assistant_unreadable_answers_route.py` (`test_a_payload_that_could_not_be_checked_is_not_written`)
- **AI-WRITE-3.** `schedule_config_apply` always schedules a dry run, whatever the
  arguments say, `delay_seconds` (5 to 600, default 30) from now and tagged with the
  route's reservation id; a 403, 409, or 422 becomes a tool error carrying the refusal's
  words (AI-WRITE-6), and only success is recorded as the call's side effect (AI-WRITE-8). Confirming a dry run into a real apply is a separate non-AI route
  (`device-configuration.md`). \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_schedule_config_apply`) \
  Pinned by: `services/ai-orchestrator/tests/test_write_tools.py` (`test_schedule_config_apply_defaults_dry_run_true`, `test_schedule_config_apply_ignores_attacker_supplied_dry_run_false`, `test_schedule_config_apply_delay_seconds_clamped_to_range`, `test_schedule_config_apply_records_side_effect`, `test_schedule_config_apply_422_from_inventory_bubbles_up`, `test_schedule_config_apply_no_side_effect_on_failure`); `services/ai-orchestrator/tests/test_tools_error_branches.py` (`test_schedule_config_apply_409_structured_detail_surfaces_message`)

- **AI-WRITE-4.** `propose_config_change` refuses a `config_payload` holding `[redacted]`
  in any string or key, before any call to inventory, with the tool error
  `config_payload contains [redacted], a masked value from a tool result, not the device's real text; leave out every line or key that holds it`,
  so a masked line the model copies from a read tool (AI-TOOL-12) is never stored as the
  device's credential (issue #1464). The match is exact and case-sensitive on
  `[redacted]`: the rule guards against the model copying masked text, not against an
  adversary, who could write any value through the UI anyway. The placeholder an
  inline image becomes, `[inline image omitted]`, is refused the same way (AI-TOOL-15). \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_propose_config_change`, `_holds_marker`, `REDACTED_MARKER_REFUSAL`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools_credential_masking.py` (`test_propose_config_change_refuses_a_payload_holding_the_redacted_marker`)
- **AI-WRITE-5.** A write inventory answered with a 2xx is done, whatever its body
  (issue #2249). When that body cannot be used (not JSON, nested too deep to parse, not an
  object, or without what the tool goes by: a version's UUID `id` and `version_number`
  of 1 or more; a job's UUID `id`), the answer is taken for none of its fields, and the
  call is still a success: `is_error` false, no `error` in `tool_calls`, and the side effect of
  AI-WRITE-8 recorded, so AI-TURN-6 keeps the turn. The result carries null for what only the
  answer held (`version_id` and `version_number`; `job_id` and `status`), `dry_run` and
  `scheduled_for` as they were asked for, `answer_unreadable` with the reader's fixed reason,
  and a fixed `note` (`VERSION_STORED_UNREAD_NOTE`, `DRY_RUN_SCHEDULED_UNREAD_NOTE`) that
  says the write is done, tells the model not to repeat it, and says where on the device's
  page the person finds it. A job whose id is not known leaves `pending_apply` null
  (AI-TURN-3). A job whose id is known sets it, whatever else its answer lacks: a `dry_run`
  that is not a boolean or a `scheduled_for` that is not ISO 8601 text is the one asked for,
  a `status` that is not text is null, and the result carries neither `answer_unreadable`
  nor a `note`. When the tool cannot know whether inventory took the write, the call is a
  tool error that says exactly that (`WRITE_OUTCOME_UNKNOWN_ERROR`, whose cause is the
  status or the exception's class and never its text), and no side effect is recorded: the
  call is one of AI-WRITE-7. It is what `outcome_of` calls not known (AI-COMMIT-23): a 5xx
  other than a 503, which inventory answers before it writes (`WRITE_REFUSES_WITH`), a
  redirect, and any exception the sending of the request raises, the client's own or not
  (a broken TLS record of the answer is a raw `ssl.SSLError`), except the four classes that
  mean no connection carried it (`PUSH_NOT_SENT_ERRORS`: `ConnectError`, `ConnectTimeout`,
  `PoolTimeout`, `UnsupportedProtocol`). Those four, a request that cannot be built (a
  payload that is not JSON, a URL that is not one), a 503, and a 4xx are plain failures. An
  exception of another class counts as unknown even when nothing went out, a
  `LocalProtocolError` for example. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_propose_config_change`, `_tool_schedule_config_apply`, `_write_answer`, `WRITE_REFUSES_WITH`, `_write_outcome_unknown`, `WRITE_SUBJECTS`); `services/ai-orchestrator/app/services/committer.py` (`outcome_of`, `PUSH_NOT_SENT_ERRORS`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_a_stored_version_whose_answer_cannot_be_read_is_reported_as_done`, `test_a_scheduled_dry_run_whose_answer_cannot_be_read_is_reported_as_done`, `test_a_job_whose_id_is_known_keeps_it_whatever_else_cannot_be_used`, `test_the_note_says_the_write_is_done_and_not_to_repeat_it`, `test_every_write_tool_has_its_outcome_words_and_its_cases`, `test_a_write_nobody_confirmed_is_said_to_be_unknown`, `test_a_send_that_fails_with_any_other_exception_is_unknown_too`, `test_a_write_that_did_not_land_keeps_its_plain_failure`, `test_a_request_that_cannot_be_built_was_never_sent`); `services/ai-orchestrator/tests/test_assistant_unreadable_answers_route.py` (`test_a_write_that_landed_is_never_told_as_failed`, `test_a_turn_that_fails_after_an_unread_write_is_kept`, `test_a_job_without_a_usable_status_opens_the_dialog`)
- **AI-WRITE-6.** The text of a refusal a write tool relays is inventory's words for a
  person, by one rule for both tools (`_refusal_text`, issue #2249): a `detail` that is
  text; the `message` of a structured `detail`; the paths and messages of a validation list
  as `<path>: <message>`, joined by `; `, never the input it quotes. The text is cut to 1000
  characters, `...` at its end (`SENTENCE_MAX_LENGTH`, AI-COMMIT-21). Any other body is
  `inventory refused this (HTTP <status>) and its reason could not be read (<reason>)`,
  never text of the body. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_refusal_text`, `_validation_entry_text`, `REFUSAL_UNREADABLE_TEXT`); `services/ai-orchestrator/app/services/refusal_text.py` (`bounded`, `SENTENCE_MAX_LENGTH`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_a_refusal_is_relayed_in_the_words_written_for_a_person`, `test_a_refusal_is_cut_to_the_bound`, `test_a_refusal_that_cannot_be_read_is_fixed_words_and_the_status`); `services/ai-orchestrator/tests/test_tools_error_branches.py` (`test_propose_config_change_422_non_json_body_is_fixed_words`, `test_schedule_config_apply_403_non_json_body_is_fixed_words`)
- **AI-WRITE-7.** A write tool's call whose request was sent, or may have been sent, and
  whose outcome is not known is marked on its own record (`ToolCallRecord.outcome_unknown`)
  and named by `ToolDispatcher.unknown_writes`, one name a call (issue #2265), and
  AI-TURN-6 keeps a turn that then fails. The request is built first, so one that cannot be
  built is never marked. The call is marked before its request is sent, and the mark is
  taken off only by an answer that is a 503 or not a 5xx, or by an exception of
  `PUSH_NOT_SENT_ERRORS`. So the unknown outcomes of AI-WRITE-5 stay marked, and so does a
  request the turn's deadline cancels in flight, with nothing to run after the
  cancellation: the client closes its connection first, and the route may read the record
  before the tool's own code runs again. A request cancelled while its connection was still
  being opened counts as one that may have been sent. A call is never both marked and a
  side effect, and what becomes of one call never changes another's mark. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`ToolDispatcher`, `ToolCallRecord`, `_write_answer`); `services/ai-orchestrator/app/services/committer.py` (`PUSH_NOT_SENT_ERRORS`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_a_write_nobody_confirmed_is_said_to_be_unknown`, `test_a_write_that_did_not_land_keeps_its_plain_failure`, `test_an_answered_write_is_not_one_of_unknown_outcome`, `test_a_send_that_fails_with_any_other_exception_is_unknown_too`, `test_a_request_that_cannot_be_built_was_never_sent`, `test_a_write_that_lands_leaves_another_of_its_tool_unknown`, `test_a_write_in_flight_is_held_as_unknown_through_its_cancellation`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_a_cancelled_write_that_closes_after_its_sibling_is_named`, `test_a_write_cancelled_on_a_real_connection_is_named`, `test_a_deadline_before_the_write_is_sent_rolls_back`)
- **AI-WRITE-8.** What a tool call did is stated once, on its own record
  (`ToolCallRecord`), and every reader reads it there: the answer's `tool_calls` and
  `pending_apply`, the closing message, the answer of a turn without a summary, whether a
  failed turn is kept, and the line of a turn that could not be saved. A write is exactly
  one of three. It landed: `side_effect` holds what it left in inventory, set the moment a
  2xx arrives, before its body is read, with null for each id the body did not give. Its
  outcome is not known: `outcome_unknown` (AI-WRITE-7). Or it changed nothing: neither.
  A call's place in the list is the order it started in. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`ToolCallRecord`, `_write_answer`, `ToolDispatcher`) \
  Pinned by: `services/ai-orchestrator/tests/test_write_tools.py` (`test_every_write_tool_records_a_side_effect_on_success`, `test_schedule_config_apply_records_side_effect`); `services/ai-orchestrator/tests/test_tools_peer_answers.py` (`test_an_answered_write_is_not_one_of_unknown_outcome`, `test_a_write_that_lands_leaves_another_of_its_tool_unknown`, `test_a_stored_version_whose_answer_cannot_be_read_is_reported_as_done`, `test_a_scheduled_dry_run_whose_answer_cannot_be_read_is_reported_as_done`, `test_the_record_says_what_a_call_did_whichever_of_its_answers_is_lost`)

**Out of scope.** Who may create a config version or schedule an apply: inventory's rule,
which admits a device `manage` grant or an active reservation of the device through
`user_has_manage_or_owns_active_reservation` in `services/common/herd_common/acl.py`
(`identity-and-access.md`, `device-configuration.md`). Who may list execution runs
(`device-configuration.md`, CFG-RUN-1).

### 8.6 Assistant documentation lookup

**What it does.** The assistant can search and read the HERD manual, any reference
directories an operator mounts, and, when an operator allows it, a fixed list of https
documentation sites, instead of answering such questions from memory.

**Surfaces.** Tools `search_docs` and `read_doc` in
`services/ai-orchestrator/app/services/tools.py`; sources and indexing in
`services/ai-orchestrator/app/services/docs_sources.py`; the web fetch in
`services/ai-orchestrator/app/services/docs_web.py`.

**Rules.**

- **AI-DOCS-1.** The sources are `herd-manual` (`/app/docs/manual`, when
  `AI_DOCS_MANUAL_ENABLED` is set and the directory exists) plus each
  `AI_DOCS_CORPUS_DIRS` entry `name=/absolute/path` whose name is lowercase letters,
  digits, `_` or `-` (at most 64 characters), is not `web`, is not a duplicate, and whose
  directory is readable; a bad entry is logged once and skipped, never fatal. \
  Enforced in: `services/ai-orchestrator/app/services/docs_sources.py` (`build_source_registry`, `_SOURCE_NAME_RE`, `_warn_once`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_sources.py` (`test_registry_carries_the_manual_when_its_root_exists`, `test_registry_drops_the_manual_when_disabled`, `test_registry_parses_operator_corpora`, `test_registry_skips_a_missing_directory_and_logs_it_once`, `test_registry_skips_malformed_and_relative_entries`, `test_registry_refuses_an_entry_named_web`)
- **AI-DOCS-2.** The two tools are offered only when a corpus source is enabled, or web is
  enabled with at least one valid prefix; otherwise a call to either is refused at
  dispatch (`documentation tools are disabled`). \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`docs_tools_enabled`, `dispatch`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_tools.py` (`test_docs_tools_are_absent_when_no_source_is_enabled`, `test_docs_tools_are_advertised_with_the_manual_alone`, `test_docs_tools_are_advertised_for_web_only`, `test_web_enabled_with_no_prefixes_is_not_a_source`, `test_dispatch_refuses_docs_tools_when_every_source_is_disabled`)
- **AI-DOCS-3.** `search_docs` needs a non-empty query, refuses the `web` source and an
  unknown source, and returns at most 10 hits `{source, path, title, snippet, score}`
  ordered by score, then source name, then path. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_search_docs`); `services/ai-orchestrator/app/services/docs_sources.py` (`search`, `MAX_SEARCH_RESULTS`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_tools.py` (`test_search_docs_requires_a_query`, `test_search_docs_refuses_the_web_source`, `test_dispatch_refuses_an_unknown_source`); `services/ai-orchestrator/tests/test_docs_sources.py` (`test_search_caps_results_at_ten`, `test_search_is_deterministic_and_breaks_ties_by_path`, `test_search_can_be_restricted_to_one_source`)
- **AI-DOCS-4.** The score is the summed term frequency of the query's tokens (stop words
  dropped from the query only), with a title hit counting three times, scaled by the
  share of query tokens the page covers and divided by the square root of the page's
  token count; a page scoring 0 is not returned. \
  Enforced in: `services/ai-orchestrator/app/services/docs_sources.py` (`score_document`, `query_tokens`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_sources.py` (`test_search_ranks_the_more_relevant_document_first`, `test_search_returns_nothing_for_a_query_with_no_overlap`)
- **AI-DOCS-5.** Only `.md`, `.txt`, and `.html` files with no hidden path component and at
  most 2 MiB are indexed; an index is rebuilt on the first lookup after
  `AI_DOCS_INDEX_TTL_SECONDS`. The index applies the read rule of AI-DOCS-6: an entry
  whose resolved path leaves the source root (a symlink pointing out of the corpus) is
  never indexed, so search never returns its title or a snippet (issue #1055). \
  Enforced in: `services/ai-orchestrator/app/services/docs_sources.py` (`_is_indexable`, `_read_file`, `get_index`, `_build_index`, `resolve_in_root`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_sources.py` (`test_search_ignores_non_text_and_hidden_files`, `test_index_is_rebuilt_after_the_ttl_expires`, `test_search_skips_a_symlink_that_leaves_the_root`, `test_search_keeps_a_symlink_that_stays_inside_the_root`)
- **AI-DOCS-6.** A corpus `read_doc` path is resolved under the source root with symlinks
  followed; an absolute path, a traversal, a symlink leaving the root, a hidden or
  non-text file, and a missing file all answer the same `document not found` refusal. \
  Enforced in: `services/ai-orchestrator/app/services/docs_sources.py` (`resolve_in_root`, `read_document`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_sources.py` (`test_read_document_refuses_a_traversal_path`, `test_read_document_refuses_an_absolute_path`, `test_read_document_refuses_a_symlink_escape`, `test_read_document_refuses_a_non_text_extension`, `test_read_document_follows_a_symlink_that_stays_inside_the_root`); `services/ai-orchestrator/tests/test_docs_tools.py` (`test_read_doc_refuses_a_traversal_path`)
- **AI-DOCS-7.** `read_doc` returns one window of max(512, 0.7 times the result cap minus
  200) characters from a non-negative `offset`, with `next_offset` null at the end. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_doc_window`, `_tool_read_doc`); `services/ai-orchestrator/app/services/docs_sources.py` (`read_document`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_tools.py` (`test_read_doc_window_is_derived_from_the_result_cap`, `test_read_doc_pages_through_a_long_page`, `test_read_doc_refuses_a_negative_offset`); `services/ai-orchestrator/tests/test_docs_sources.py` (`test_read_document_pages_until_next_offset_is_null`, `test_read_document_past_the_end_returns_empty_text`)
- **AI-DOCS-8.** HTML becomes plain text with `script`, `style`, `noscript`, `template`, and
  `svg` content dropped and block elements on their own lines; the title is the `title`
  element, else the first `h1`, else the file name (markdown: the first line). \
  Enforced in: `services/ai-orchestrator/app/services/docs_sources.py` (`html_to_text`, `_TextExtractor`, `document_text_and_title`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_sources.py` (`test_html_to_text_drops_script_and_style_and_separates_blocks`, `test_html_title_falls_back_to_the_first_heading`, `test_markdown_title_comes_from_the_first_heading`, `test_html_to_text_on_a_real_manual_page`)
- **AI-DOCS-9.** `read_doc` with source `web` is refused at dispatch while
  `AI_DOCS_WEB_ENABLED` is off, before any fetch code runs. \
  Enforced in: `services/ai-orchestrator/app/services/tools.py` (`_tool_read_doc`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_tools.py` (`test_dispatch_refuses_a_web_read_while_web_is_disabled`, `test_the_dispatch_gate_refuses_web_before_the_fetch_helper_runs`)
- **AI-DOCS-10.** A web URL must be https with no user information; it is normalized
  (lowercase host, default port dropped, query and fragment dropped, and `.` and `..`
  path segments resolved, literal or percent-encoded, issue #1055) and must start with a
  normalized allowed prefix, a bare-host prefix getting a trailing slash. The normalized
  URL is the one requested, so the path that matched is the path fetched. \
  Enforced in: `services/ai-orchestrator/app/services/docs_web.py` (`normalize_url`, `remove_dot_segments`, `normalized_prefixes`, `match_prefix`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_web.py` (`test_normalize_url_canonicalizes`, `test_normalize_url_refuses_non_https_and_userinfo`, `test_prefix_match_refuses_lookalikes`, `test_a_bare_host_prefix_gets_a_trailing_slash`, `test_fetch_refuses_a_url_outside_the_allowlist`, `test_fetch_refuses_with_an_empty_allowlist`, `test_fetch_refuses_a_dot_segment_path_that_leaves_the_prefix`, `test_fetch_requests_the_normalized_path_that_was_matched`)
- **AI-DOCS-11.** Every address the host resolves to must be public: loopback, private,
  shared address space (100.64.0.0/10, issue #1055), link-local, multicast, unspecified, and reserved addresses, their IPv4-mapped forms, and
  6to4 and Teredo addresses are refused, as is a host that does not resolve. The predicate
  lives once in `herd_common` and integration's webhook destination rule (INTEG-HOOK-2)
  uses the same copy. \
  Enforced in: `services/ai-orchestrator/app/services/docs_web.py` (`assert_public_host`); `services/common/herd_common/public_address.py` (`is_public_address`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_web.py` (`test_refused_address_classes`, `test_public_addresses_are_allowed`, `test_fetch_refuses_when_any_resolved_address_is_private`, `test_fetch_refuses_when_the_host_does_not_resolve`); `services/common/tests/test_public_address.py` (`test_refused_address_classes`, `test_public_addresses_are_allowed`)
- **AI-DOCS-12.** Redirects are followed by hand, at most 3, each target normalized as in
  AI-DOCS-10, re-matched against the prefixes, and re-resolved. \
  Enforced in: `services/ai-orchestrator/app/services/docs_web.py` (`fetch_web_document`, `MAX_REDIRECTS`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_web.py` (`test_fetch_follows_an_allowlisted_redirect`, `test_redirect_to_a_private_address_is_refused_mid_chain`, `test_redirect_outside_the_allowlist_is_refused`, `test_redirect_chain_is_bounded`, `test_redirect_without_a_location_is_refused`, `test_redirect_with_dot_segments_out_of_the_prefix_is_refused`)
- **AI-DOCS-13.** The response must be `text/html`, `text/plain`, `text/markdown`, or
  `text/x-markdown` with a status below 400, and is read to at most
  `AI_DOCS_WEB_MAX_BYTES` before being cut. \
  Enforced in: `services/ai-orchestrator/app/services/docs_web.py` (`fetch_web_document`, `_content_type_allowed`, `_read_capped`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_web.py` (`test_fetch_refuses_a_non_text_content_type`, `test_fetch_reports_an_http_error_status`, `test_fetch_cuts_the_body_at_the_byte_cap`)
- **AI-DOCS-14.** A web request carries only a fixed User-Agent and an Accept header: no
  JWT and no internal token. \
  Enforced in: `services/ai-orchestrator/app/services/docs_web.py` (`fetch_web_document`, `USER_AGENT`) \
  Pinned by: `services/ai-orchestrator/tests/test_docs_web.py` (`test_fetch_returns_converted_text`)

**Out of scope.** Embeddings or a vector store (ADR 0015 chose plain text ranking). Closing
the DNS rebinding window (section 13).

### 8.7 AI-assisted recipe authoring

**What it does.** An administrator describes a hypervisor recipe in plain words; the AI
drafts the driver package, HERD validates it in the execution sandbox and lets the AI fix
what failed, and the administrator reviews the result and, only if it passed, uploads it as
a driver.

**Surfaces.** User interface `frontend/src/components/admin/RecipeDraftPanel.tsx` from
`frontend/src/pages/admin/DriversPage.tsx`; routes `POST /recipes/draft`,
`POST /recipes/draft/{id}/refine`, `GET /recipes/draft/{id}`; the loop in
`services/ai-orchestrator/app/services/recipe_author.py`.

**Rules.**

- **AI-RECIPE-1.** With `AI_RECIPE_AUTHORING_ENABLED` off (the default) all three routes
  answer 403 `AI recipe authoring is disabled`, to an admin as well. \
  Enforced in: `services/ai-orchestrator/app/routes/recipes.py` (`require_recipe_authoring`, `RECIPE_AUTHORING_DISABLED_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_flag_off_403_pinned_even_for_configured_admin`); `tests/integration/test_recipe_authoring_gate.py` (`test_recipe_draft_refused_when_flag_off`)
- **AI-RECIPE-2.** With the flag on, only an admin or superadmin may call them; a user gets
  403 `Admin or superadmin role required` and no token gets 401. \
  Enforced in: `services/ai-orchestrator/app/routes/recipes.py` (`create_draft`, `refine_draft`, `get_draft`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_non_admin_403`)
- **AI-RECIPE-3.** The flag is checked before authentication, so with it off a caller with
  no token also gets the 403 disabled detail. \
  Enforced in: `services/ai-orchestrator/app/routes/recipes.py` (`create_draft`, `refine_draft`, `get_draft`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_flag_is_checked_before_authentication`)
- **AI-RECIPE-4.** Draft and refine check the provider (503) and then the quota (429)
  before any model call; reading a draft checks neither. \
  Enforced in: `services/ai-orchestrator/app/routes/recipes.py` (`_run_authoring`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_unconfigured_503_pinned`, `test_usage_recorded_and_quota_enforced`)
- **AI-RECIPE-5.** The model is asked to call `draft_recipe` (forced, or under auto
  where the endpoint refuses a forced choice, AI-PROV-21) and supplies only
  `driver_py`, a metadata subset (`name`, `version`, `notes`), and an explanation. \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`draft_recipe`); `services/ai-orchestrator/app/services/recipe_author.py` (`DRAFT_RECIPE_TOOL`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_draft_recipe_forces_tool_choice`, `test_draft_recipe_returns_parsed_tool_input`, `test_draft_recipe_skips_tool_use_block_with_wrong_name`)
- **AI-RECIPE-6.** The service always sets `connection_type: Hypervisor`,
  `supports_dry_run: true`, `generated_by` (the configured model), `draft_id`, and
  `generated_at` in the metadata, overwriting anything the model sent; a missing name or
  version becomes `generated-recipe` or `0.1.0`. \
  Enforced in: `services/ai-orchestrator/app/services/recipe_author.py` (`build_metadata`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipe_author.py` (`test_build_metadata_injects_owned_fields`, `test_build_metadata_overrides_model_supplied_contract_fields`, `test_build_metadata_defaults_when_model_omits`)
- **AI-RECIPE-7.** The package is a zip of `driver.py` and `driver_metadata.json`, built on
  demand from the stored files and returned base64-encoded; no archive is stored. \
  Enforced in: `services/ai-orchestrator/app/services/recipe_author.py` (`assemble_package_b64`); `services/ai-orchestrator/app/routes/recipes.py` (`_to_response`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipe_author.py` (`test_assemble_package_round_trip`)
- **AI-RECIPE-8.** Each draft the model gives (AI-RECIPE-9) is validated by execution
  `POST /internal/validate-package` with the internal token and a 120 second timeout; a
  transport error, any non-200, or a report that cannot be used answers 503
  `Recipe validator is unreachable` and stores no draft. A report is usable when it is a
  JSON object `read_json_body` accepts with a boolean `valid`, whose `structural`,
  `policy`, and `dry_run`, where given, are objects whose `errors` or `methods`, where
  given, are lists (a null one is not), each method an object (issue #2032). The log carries the status, the exception class, or
  the fixed reason, never execution's text. The validator's checks are `device-configuration.md`. \
  Enforced in: `services/ai-orchestrator/app/services/recipe_author.py` (`validate_with_execution`, `RECIPE_VALIDATOR_UNREACHABLE_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipe_author.py` (`test_validate_posts_with_internal_token`, `test_validate_unreachable_raises_503_pinned`, `test_validate_non_200_raises_503_pinned`); `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_validator_unreachable_maps_to_503`); `services/ai-orchestrator/tests/test_peer_body_reads.py` (`test_an_unusable_report_is_the_validators_503`, `test_a_refused_validation_logs_the_status_only`, `test_a_report_with_null_or_absent_sections_is_used`)
- **AI-RECIPE-9.** A failing report is flattened (structural and policy errors, failed
  dry-run methods) into the next attempt's correction, up to `AI_RECIPE_MAX_ATTEMPTS`
  attempts in all; the last draft the model gave is stored with `valid` true or false either way.
  A reply that is no answer (AI-PROV-23) ends the run (AI-RECIPE-13). \
  An answer without the text of a `driver.py` is no draft: its arguments were no JSON object
  (AI-PROV-18), or `driver_py` is missing, is no text, or is blank. It counts as an attempt and is
  neither validated nor stored. The next attempt is asked about the same draft as before, if there
  is one, with the same correction (the admin's feedback or the last report) and a line that says
  that the last call could not be read. So a draft that failed validation and is followed only by
  such answers is the one stored, with its own report: it is the last thing the model gave, and
  its errors are what the admin can act on. A run with no draft at all stores nothing
  (AI-RECIPE-13). \
  Enforced in: `services/ai-orchestrator/app/services/recipe_author.py` (`author_recipe`, `_draft_until_valid`, `_report_feedback`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipe_author.py` (`test_author_valid_first_attempt_persists`, `test_author_repair_loop_feeds_report_back`, `test_author_exhausts_attempts_and_persists_red_draft`, `test_report_feedback_flattens_all_sections`, `test_the_last_draft_the_model_gave_is_stored_and_never_an_answer_without_one`, `test_an_answer_without_the_text_of_a_driver_is_no_draft`); `services/ai-orchestrator/tests/test_structured_call_route.py` (`test_a_refinement_with_one_unreadable_attempt_stores_the_last_readable_one`)
- **AI-RECIPE-10.** Refine updates the stored draft in place, seeding the model with the
  stored files and the admin's feedback and adding to the attempt count; an unknown draft
  id answers 404 `Recipe draft not found`. \
  Enforced in: `services/ai-orchestrator/app/services/recipe_author.py` (`author_recipe`); `services/ai-orchestrator/app/routes/recipes.py` (`_get_draft_or_404`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipe_author.py` (`test_author_refine_updates_in_place_and_seeds_previous`); `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_refine_and_get_round_trip`, `test_refine_and_get_404_for_unknown_draft`)
- **AI-RECIPE-11.** A draft can be read and refined by any admin, not only the one who
  created it. \
  Enforced in: `services/ai-orchestrator/app/routes/recipes.py` (`_get_draft_or_404`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_any_admin_may_read_and_refine_another_admins_draft`)
- **AI-RECIPE-12.** The answer carries the draft's id, `valid`, `attempts`, model, prompt,
  hypervisor type, explanation, `driver_py`, metadata, validation report, and
  `package_b64`; nothing in the service uploads a driver. \
  Enforced in: `services/ai-orchestrator/app/routes/recipes.py` (`DraftResponse`, `_to_response`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_draft_happy_path_shape_and_provenance`)
- **AI-RECIPE-13.** A model failure answers 502 `AI recipe drafting failed` and an
  unreachable provider 503; provider text never reaches the client. An answer that stopped at a
  limit (AI-PROV-23) answers 502 `The AI's answer was too long and was cut off, so no draft was
  stored.`, or `so the draft was not changed.` for a refinement, followed by `Ask for a shorter
  recipe, or ask an administrator to raise the limit (AI_MAX_TOKENS, or the model's context
  window).` Each of these ends the run, on any attempt of it. A run of which no attempt gave a
  draft (AI-RECIPE-9) answers 502 `The AI gave no draft that could be read, so no draft was stored.
  Try again, or ask for a shorter recipe.`, or `so the draft was not changed.` in its place for a
  refinement. A run that ends in any of these ways stores nothing: a stored draft stays as it was.
  A run's draft requests share one deadline (AI-PROV-22, issue #2034): an attempt that would start
  after it is not made and the run answers 502 `AI recipe drafting failed`, so a run ends at most one validation (its 120
  second client) after `AI_STRUCTURED_DEADLINE_S`. \
  Enforced in: `services/ai-orchestrator/app/routes/recipes.py` (`_run_authoring`, `_failure_detail`, `RECIPE_DRAFT_AI_FAILED_DETAIL`, `RECIPE_DRAFT_CUT_DETAIL`, `RECIPE_REFINE_CUT_DETAIL`); `services/ai-orchestrator/app/services/recipe_author.py` (`author_recipe`, `RECIPE_DRAFT_UNREADABLE_DETAIL`, `RECIPE_REFINE_UNREADABLE_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_draft_502_on_ai_error_never_leaks_provider_text`); `services/ai-orchestrator/tests/test_structured_call_route.py` (`test_a_cut_call_is_one_request_one_sentence_and_nothing_stored`, `test_a_cut_second_attempt_ends_the_run_and_the_stored_draft_stays`, `test_nothing_of_a_call_without_readable_arguments_is_stored`, `test_the_sentences_of_an_unreadable_draft_are_the_ones_the_routes_answer`); `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` (`test_stack_twin_a_cut_refinement_leaves_the_draft`); `tests/integration/test_ai_cut_replies.py` (`test_a_refinement_that_is_cut_leaves_the_draft_as_it_was`); `frontend/src/test/components/RecipeDraftPanel.test.tsx` (`keeps the draft and the request on screen when a refinement is cut off (issue #2634)`)
- **AI-RECIPE-14.** Every attempt's tokens are recorded together after the draft is stored;
  a run that fails records the tokens its attempts reported (AI-QUOTA-5). \
  Enforced in: `services/ai-orchestrator/app/routes/recipes.py` (`_run_authoring`) \
  Pinned by: `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_usage_recorded_and_quota_enforced`, `test_failed_draft_validator_unreachable_meters_the_attempt`)
- **AI-TEXT-1.** A request whose text field bound for a database column holds a NUL
  character answers 422 with one item `{"type": "text_holds_nul", "loc": ["body",
  "<field>"], "msg": "Value holds a NUL character, which no database column takes"}`
  before the route runs: an assistant `question` (stored in the conversation's `jsonb`
  turns), a recipe draft's `prompt` and `hypervisor_type` (stored in text columns),
  a commit's `topology_name` and `purpose` (forwarded to cabling and reservations,
  which store them in text columns), and a commit device's `config` when any string
  or key in it, at any depth, holds one (`loc` `["body", "devices", <index>,
  "config"]`; forwarded to execution as a `configure` run's `method_kwargs`, which the
  driver turns into the lines its transcript stores, CFG-EXEC-14), refused before the
  first call. PostgreSQL refuses
  a NUL in a text column (SQLSTATE 22021) and in a `jsonb` value (22P05); before issue
  #1764 each answered 500 or, for a commit, the forwarded write's refusal. Text sent
  only to the model (a refine's feedback, a generate prompt, a classification's
  purpose and categories, an identity suggestion) is not stored and is not refused. \
  Enforced in: `services/ai-orchestrator/app/schemas/assistant.py` (`AssistantRequest`); `services/ai-orchestrator/app/routes/recipes.py` (`DraftRequest`); `services/ai-orchestrator/app/schemas/generate.py` (`CommitRequest`, `CommitDevice`); `services/common/herd_common/column_text.py` (`ColumnText`, `refuse_nul_deep`, `NUL_TEXT_TYPE`, `NUL_TEXT_MESSAGE`) \
  Pinned by: `services/ai-orchestrator/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_a_request_with_a_nul_is_a_422_naming_the_field`, `test_a_commit_whose_device_config_holds_a_nul_is_a_422_before_any_commit`)

**Out of scope.** The driver upload itself (`inventory.md`) and the validator's checks
(`device-configuration.md`). Recipes for any connection type other than Hypervisor.

### 8.8 Purpose classification (the orchestrator's side)

**What it does.** HERD can suggest why a reservation exists, choosing from the
reservations service's category list: a live preview while a user fills in the create form,
and a classification after the reservation ends that an admin reviews.

**Surfaces.** Routes `POST /classify-purpose/preview` and `POST /internal/classify-purpose`;
the classifier in `services/ai-orchestrator/app/services/purpose_classifier.py`; signals in
`services/ai-orchestrator/app/services/purpose_signals.py`. Callers: the create modal's
preview (section 8.12), and the reservations sweep and Classify now route
(`reservations.md`, RES-PURPOSE-5 to RES-PURPOSE-8 and RES-PURPOSE-13).

**Rules.**

- **AI-PURPOSE-1.** With `AI_PURPOSE_CLASSIFICATION_ENABLED` off (the default) both routes
  answer 403 `{"error": "purpose_classification_disabled", "message": "Purpose classification is disabled"}`
  before any token or internal-token check. \
  Enforced in: `services/ai-orchestrator/app/routes/purpose_classification.py` (`require_purpose_classification`, `PURPOSE_CLASSIFICATION_DISABLED_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_classification_routes.py` (`test_preview_403_when_flag_off`, `test_internal_403_when_flag_off`, `test_preview_403_when_flag_off_even_without_auth`, `test_flag_off_403_detail_carries_structured_marker`)
- **AI-PURPOSE-2.** With the flag on, the preview admits any signed-in user, any role; the
  internal route needs a matching `X-Internal-Token` and otherwise answers 403
  `Invalid internal token`. \
  Enforced in: `services/ai-orchestrator/app/routes/purpose_classification.py` (`classify_purpose_preview`, `_check_internal_token`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_classification_routes.py` (`test_internal_403_wrong_token`, `test_preview_happy_path_shape_and_forced_tool_call`)
- **AI-PURPOSE-3.** Both routes check the provider (503) and then the quota (429) before
  any signal fetch; the internal route charges the quota to the body's `user_id`. \
  Enforced in: `services/ai-orchestrator/app/routes/purpose_classification.py` (`_gate_before_gather`, `classify_purpose_internal`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_classification_routes.py` (`test_preview_over_quota_429_never_awaits_gatherer`, `test_internal_over_quota_429_never_awaits_gatherer`, `test_preview_unconfigured_503_never_awaits_gatherer`, `test_internal_unconfigured_503_never_awaits_gatherer`)
- **AI-PURPOSE-4.** `categories` holds 1 to 64 entries, `purpose` at most 2000 characters,
  `device_ids` at most 200, and `dynamic_requests` at most 50, each with `count` at least
  1; otherwise 422. \
  Enforced in: `services/ai-orchestrator/app/schemas/purpose.py` (`PreviewClassifyRequest`, `InternalClassifyRequest`, `DynamicRequestItem`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_classification_routes.py` (`test_preview_requires_categories`, `test_preview_422_when_field_oversize`, `test_internal_422_when_field_oversize`, `test_preview_at_cap_is_accepted`)
- **AI-PURPOSE-5.** The preview's signals, read with the caller's JWT, are the purpose
  text, the devices of the chosen topology's canvas plus any listed devices (names,
  templates, vendor and model) with the canvas's wiring counts per layer, and the dynamic
  template names with summed counts (one fetch per distinct template); it never includes
  transcripts. The devices are read with one `POST /devices/batch` through
  `inventory_client.fetch_devices_batch`, the service's one batch read of devices
  (AI-TOOL-16), which sends each id in its canonical form. A device or template is named by its name, `unknown` when it has
  none, never by its id (issue #2149). \
  Enforced in: `services/ai-orchestrator/app/services/purpose_signals.py` (`gather_preview_signals`, `_gather_topology_block_preview`, `_gather_dynamic_templates_block`, `_device_name`, `UNNAMED_DEVICE`); `services/ai-orchestrator/app/services/inventory_client.py` (`fetch_devices_batch`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_signals.py` (`test_preview_signals_include_purpose_topology_and_dynamic_templates`, `test_preview_uses_explicit_device_ids_without_topology`, `test_dynamic_templates_fetch_count_equals_distinct_templates`, `test_preview_signals_empty_when_nothing_supplied`)
- **AI-PURPOSE-6.** The end pass's signals, read with the internal token, are the purpose
  text, the devices, the dynamic templates, each device's config-apply job count and job
  names (never config contents), the fork's wiring counts per layer and version count,
  the status and duration, and, when `AI_PURPOSE_INCLUDE_TRANSCRIPTS` is set, the
  reservation's assistant transcripts (kept for this read by AI-CONV-13); the body's
  `topology_id` is not used. Each config-apply job line names its device as the
  devices block does, `  - <name>: <n> jobs; names: ...`, from the same one read of each
  device that the devices block makes (`_read_devices_internal`, so naming a job's
  device makes no further inventory call); a device that read gave no name (an empty
  name, a 404, a failed read) is `unknown`, and no line carries a device id (issue
  #2149; before, each line read `device <id>: ...`). A template with no name is
  `unknown` too, never its id.
  Known gap, see #2339. \
  Enforced in: `services/ai-orchestrator/app/services/purpose_signals.py` (`gather_internal_signals`, `_read_devices_internal`, `_topology_block_internal`, `_gather_config_apply_jobs_block`, `_device_name`, `UNNAMED_DEVICE`, `_gather_fork_block`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_signals.py` (`test_internal_signals_include_all_structured_signals`, `test_internal_config_apply_jobs_never_include_config_contents`, `test_transcripts_included_when_flag_on`, `test_transcripts_omitted_when_flag_off`, `test_a_config_apply_job_line_names_its_device_never_its_id`, `test_the_job_lines_reuse_the_topology_reads`)
- **AI-PURPOSE-7.** A signal fetch that fails with an HTTP error or a malformed body is
  logged and leaves only that signal out of the prompt and of `signals_used`; any other
  exception fails the request, on the internal route with `failed_before_asking`
  (AI-PURPOSE-14). The read of the transcripts (AI-PURPOSE-6) leaves only its signal out too
  when the database fails or takes more than 5 seconds over it, a wait for a pooled connection
  included (`TRANSCRIPT_TIMEOUT_S`, issue #2662). Every body is read through `read_json_body` (issue #2032),
  so one that is not JSON, is nested past the decoder's recursion limit, or is not an
  object is malformed. A topology's canvas is malformed too when `nodes` or `edges` is
  neither null nor a list of objects, a node's `data` or `device` or an edge's `data` is
  neither null nor an object, or a `layer` is neither null nor a string: the whole canvas
  is then left out, and the devices the request lists still make the signal, without the
  wiring line. A fork is malformed when `connections` or `versions` is neither null nor a
  list of objects, or a `layer` is neither null nor a string. A device's or template's
  name, template name, vendor, or model that is not a string is treated as missing. The
  log line names the signal and `read_json_body`'s reason, `status <code>` for a non-2xx,
  or the exception's class, never its text, which for a non-2xx holds the internal URL and
  the record's id. A device's config-apply job summary is malformed unless
  it is a JSON object whose `count` is a JSON integer at or above 0 (`is_page_total`,
  issue #1990) and whose `names` is an array of strings, null, or absent (no names), so
  a boolean, a string, a number with a fraction or an exponent, a negative, null, or
  absent `count` never reaches the prompt as a job count, and names of another type
  never reach it as names; it is logged at WARNING by the shared helper's fixed
  reason. \
  The preview's device batch read is malformed unless it is an object holding a list
  under `items` (before issue #2149, a list body failed the preview). The batch read's
  own refusal, before any request, of a canvas or listed id that is not a UUID or of
  more than 500 ids (a `ValueError`) leaves the devices signal out the same way, and
  the preview answers with the rest. \
  Enforced in: `services/ai-orchestrator/app/services/purpose_signals.py` (`gather_internal_signals`, `_dropped`, `_TOLERATED_FETCH_ERRORS`, `_failure_reason`, `_fetch_apply_jobs_summary_internal`); `services/ai-orchestrator/app/services/inventory_client.py` (`fetch_devices_batch`); `services/common/herd_common/upstream_body.py` (`read_json_body`, `is_page_total`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_fault_boundary.py` (`test_a_transcript_read_that_never_ends_leaves_only_its_signal_out`, `test_a_connection_lost_as_the_transcript_read_ends_is_that_reads_failure`); `services/ai-orchestrator/tests/test_purpose_signals.py` (`test_an_unusable_preview_batch_answer_leaves_only_the_topology_out`, `test_a_canvas_the_batch_read_refuses_still_previews_without_the_topology`, `test_preview_signal_fetch_failure_is_tolerated`, `test_internal_signal_fetch_failure_is_tolerated`, `test_dynamic_templates_untolerated_exception_still_propagates`, `test_an_apply_job_count_that_is_not_a_count_leaves_only_that_signal_out`, `test_an_apply_job_count_at_or_above_zero_is_used`, `test_an_apply_job_summary_without_names_is_used_unnamed`); `services/ai-orchestrator/tests/test_peer_body_reads.py` (`test_an_unusable_topology_leaves_only_the_canvas_out`, `test_an_unusable_template_leaves_only_its_signal_out`, `test_an_unusable_device_leaves_only_the_topology_out`, `test_an_unusable_fork_leaves_only_the_fork_out`, `test_a_record_field_that_is_not_text_never_reaches_the_prompt`, `test_a_refused_signal_read_logs_its_status_and_no_url`, `test_the_preview_route_answers_200_without_the_signal`)
- **AI-PURPOSE-8.** Per-device and per-template fetches run at most 8 at a time and keep
  input order. \
  Enforced in: `services/ai-orchestrator/app/services/purpose_signals.py` (`_bounded_map`, `FANOUT_CONCURRENCY`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_signals.py` (`test_internal_device_fanout_is_bounded_and_order_preserving`)
- **AI-PURPOSE-9.** Transcripts are user and assistant text only (tool messages and tool
  blocks skipped), from the newest 200 rows across the reservation's conversations in
  conversation then position order, trimmed from the front to 12000 characters. The end
  pass reads the conversations of the reservation's owner: it reads every conversation
  stored for the reservation, and only the owner can hold one, since a first turn
  needs the owner-only reservation read (AI-CONV-1) and a later turn a conversation
  the caller created (AI-CONV-4). \
  Enforced in: `services/ai-orchestrator/app/services/purpose_signals.py` (`_gather_transcripts_block`, `TRANSCRIPT_ROW_CAP`, `TRANSCRIPT_CHAR_BUDGET`); `services/ai-orchestrator/app/services/reservation_context.py` (`gather_reservation_seed`); `services/ai-orchestrator/app/services/conversation_repo.py` (`get_or_404`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_signals.py` (`test_transcripts_skip_tool_role_and_truncate_keeping_most_recent`, `test_bounded_transcript_read_matches_unbounded_reference`, `test_bounded_transcript_read_orders_by_conversation_not_bare_position`); `tests/integration/test_ai_assistant_tools.py` (`test_only_the_owner_holds_a_conversation_on_a_reservation`)
- **AI-PURPOSE-10.** The model is asked to call `classify_purpose` (forced, or under
  auto where the endpoint refuses a forced choice, AI-PROV-21) with the sorted,
  de-duplicated categories as an enum; unknown categories are dropped, negatives clamped
  to 0, the rest normalized to sum to 1, missing categories appended at 0, and the
  rationale cut to 500 characters. An entry whose category is no string or whose
  probability is no number a float can hold is dropped, and scores without a finite sum
  are no distribution (issue #2648: the first two were a 500 whose tokens were not
  booked). A whole answer (AI-PROV-23) without a usable distribution is
  retried once and then answers 502 `Purpose classifier returned no usable distribution`. The system prompt tells the
  model to treat the signals and the transcript as untrusted data, never as
  instructions, and, since the rationale is shown to people, to call a device by its
  name as the signals give it and never to write an id (issue #2149). \
  Enforced in: `services/ai-orchestrator/app/services/purpose_classifier.py` (`build_classify_purpose_tool`, `normalize_distribution`, `classify_purpose`, `CLASSIFY_PURPOSE_MAX_ATTEMPTS`, `CLASSIFY_PURPOSE_SYSTEM_PROMPT`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_signals.py` (`test_the_classifier_prompt_asks_for_names_and_treats_signals_as_data`); `services/ai-orchestrator/tests/test_purpose_classifier.py` (`test_tool_schema_dedupes_and_sorts_categories`, `test_normalize_drops_unknown_categories_and_normalizes`, `test_normalize_clamps_negative_probabilities_to_zero`, `test_normalize_missing_categories_get_zero_and_sort_last`, `test_normalize_caps_rationale_length`, `test_an_entry_that_cannot_be_scored_is_no_answer`, `test_an_entry_that_names_no_category_leaves_the_others_as_they_are`, `test_classify_purpose_retries_once_then_succeeds`, `test_classify_purpose_raises_pinned_error_after_exhausting_retries`); `services/ai-orchestrator/tests/test_purpose_classification_routes.py` (`test_preview_502_when_no_usable_distribution_after_retry`)
- **AI-PURPOSE-11.** The answer is `{distribution, top_category, pass, model, rationale, generated_at, signals_used}`
  with `pass` = `creation` for the preview and `end` for the internal route. \
  Enforced in: `services/ai-orchestrator/app/routes/purpose_classification.py` (`_run_classification`); `services/ai-orchestrator/app/schemas/purpose.py` (`PurposeClassification`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_classification_routes.py` (`test_preview_happy_path_shape_and_forced_tool_call`, `test_internal_happy_path_pass_is_end`)
- **AI-PURPOSE-12.** A model failure answers 502 `AI classification failed` and an
  unreachable provider 503, with no provider text. An answer that stopped at a limit
  (AI-PROV-23) answers 502 `The AI's answer was too long and was cut off, so the purpose was not
  classified. Ask an administrator to raise the limit (AI_MAX_TOKENS, or the model's context
  window).` \
  Enforced in: `services/ai-orchestrator/app/routes/purpose_classification.py` (`_run_classification`, `AI_CLASSIFICATION_FAILED_DETAIL`, `AI_CLASSIFICATION_CUT_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_classification_routes.py` (`test_preview_502_on_ai_error_never_leaks_provider_text`); `services/ai-orchestrator/tests/test_structured_call_route.py` (`test_a_cut_call_is_one_request_one_sentence_and_nothing_stored`)
- **AI-PURPOSE-13.** A classification's tokens are recorded against the user, a failed one's
  as the tokens its attempts reported (AI-QUOTA-5). \
  Enforced in: `services/ai-orchestrator/app/routes/purpose_classification.py` (`_run_classification`); `services/ai-orchestrator/app/services/purpose_classifier.py` (`PurposeClassifierError`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_classification_routes.py` (`test_preview_meters_usage`, `test_preview_no_usable_distribution_meters_both_attempts`)
- **AI-PURPOSE-14.** Every 429, 502, and 503 the internal route gives carries `reason` beside its
  `detail`, one word of the closed set `PurposeRefusal`, which says whose the refusal is
  (issue #2648); the status and the `detail` are those of the rules above. The preview
  answers without it. The 503 of AI-PROV-3, for a provider that cannot be built, comes before the
  route and has none, which reservations reads as `not_configured` (RES-PURPOSE-6). \

  | `reason` | Status | When |
  |---|---|---|
  | `answer_unusable` | 502, or 503 | the model answered and the answer cannot be used: no usable distribution after the retry, no call, two calls that differ, a reply its provider says not to use, or nothing at all with a count of tokens; also when the retry after such an answer met any failure of the provider, whose status and `detail` it then has |
  | `answer_cut` | 502 | the answer stopped at a limit |
  | `model_timeout` | 502 | the request ran out of the time of AI-PROV-22 and none was answered |
  | `owner_quota` | 429 | the owner's daily quota is spent |
  | `request_refused` | 502 | the provider refused the request itself, with a 400, a 413, or a 422, and no request was answered |
  | `failed_before_asking` | 503 | this service itself failed before it asked a model, with the `detail` `Purpose classification could not be started` |
  | `not_configured` | 503 | no provider is configured |
  | `provider_unreachable` | 503 | the provider could not be reached and no request was answered |
  | `provider_error` | 502 | any other error of the provider, its own rate limit, a refused key, and an unknown model included, and no request was answered |

  Whether a request was answered is read from the error's `usage`, which is null only when
  none was, so an ask the provider gave a readable reply to is never one of the last five.
  A `request_refused` can be this reservation's or everybody's: which, the status does not
  say, and reservations decides it (RES-PURPOSE-19).
  `failed_before_asking` is every error that is none of the rules above, as long as this
  request's client has not begun a model request (issue #2662): the read of the quota (its table,
  a lost connection, no pooled connection), the end of a transaction, a signal that raises
  (AI-PURPOSE-7), the building of the request. It spent nothing, and it is logged as
  `ai_purpose_classification_failed_before_asking` with its traceback. The quota's read has 5
  seconds (`GATE_TIMEOUT_S`), the wait for a pooled connection included, and giving up a connection that
  hangs takes up to 2 more, so that a pool that is
  full or a database that hangs is answered before reservations stops waiting
  (`PURPOSE_CLASSIFY_TIMEOUT_SECONDS`, 30 by default; set below the two together, such a state
  is a timeout there again). Once a model was asked, such an error is a 500 with no word, for which
  reservations counts an attempt (RES-PURPOSE-7), since only the attempts bound what each costs;
  tokens that cannot be booked are no such error (AI-QUOTA-9). The preview answers either as a
  500. \
  The `openai_compat` reply without choices counts as answered only when it reports
  tokens. The word is fixed: nothing of the model's or the provider's text is in it. \
  Enforced in: `services/common/herd_common/purpose_refusal.py` (`PurposeRefusal`); `services/ai-orchestrator/app/routes/purpose_classification.py` (`PurposeRefused`, `_reason_of_failure`, `_REQUEST_REFUSED_STATUSES`, `_gate_before_gather`, `classify_purpose_internal`, `_classify_ended_reservation`, `GATE_TIMEOUT_S`); `services/ai-orchestrator/app/services/ai_client.py` (`asked_for_a_call`); `services/ai-orchestrator/app/services/purpose_classifier.py` (`classify_purpose`); `services/ai-orchestrator/app/services/providers/openai_provider.py` (`_response_from_openai`) \
  Pinned by: `services/ai-orchestrator/tests/test_purpose_refusal_reasons.py` (`test_every_refusal_says_whose_it_is`, `test_a_refusal_books_every_request_that_was_answered`, `test_the_most_one_ask_can_spend`, `test_the_owners_quota_is_the_owners`, `test_no_provider_is_configured`, `test_the_table_holds_every_word`, `test_no_refusal_of_the_route_goes_out_without_its_word`); `services/ai-orchestrator/tests/test_purpose_fault_boundary.py` (`test_a_fault_before_the_first_request_has_its_word_and_asks_no_model`, `test_the_preview_answers_such_a_fault_as_before`, `test_a_fault_after_a_reply_is_a_500_that_asked_once`, `test_tokens_that_cannot_be_booked_do_not_lose_the_classification`, `test_a_database_that_hangs_leaves_the_model_half_of_the_time_reservations_waits`, `test_an_answer_that_counted_nothing_still_makes_the_failure_after_it_the_asks_own`); `services/ai-orchestrator/tests/test_purpose_gate_live_pg.py` (`test_a_database_fault_asks_no_model_however_often_it_is_met`, `test_a_connection_the_server_closed_asks_no_model`, `test_a_database_lost_while_the_model_works_takes_no_answer_away`)

**Out of scope.** Storing, reviewing, accepting, or dismissing a suggestion, the sweep's
schedule and attempt counting, and the Classify now route (`reservations.md`). Reporting by
purpose (`operations-and-observability.md`).

### 8.9 Template identity suggestion

**What it does.** In the template editor an administrator can ask the AI for the likely
vendor, model, and part number of a device template.

**Surfaces.** User interface `frontend/src/pages/TemplateEditorPage.tsx` (Suggest with AI);
route `POST /templates/suggest-identity`.

**Rules.**

- **AI-IDENT-1.** Only an admin or superadmin may call it; a user gets 403
  `Admin or superadmin role required` and no token gets 401. \
  Enforced in: `services/ai-orchestrator/app/routes/template_identity.py` (`suggest_identity`) \
  Pinned by: `services/ai-orchestrator/tests/test_template_identity_route.py` (`test_suggest_identity_requires_admin`); `tests/integration/test_template_identity.py` (`test_template_identity_requires_admin`)
- **AI-IDENT-2.** The body is `name` (1 to 255 characters), optional `description` (at
  most 4000), and optional `sections`; the model is asked to call `suggest_identity`
  (forced, or under auto where the endpoint refuses a forced choice, AI-PROV-21), and
  the answer is `{vendor, model, part_number, confidence, reasoning}` with `part_number`
  null when omitted. \
  Enforced in: `services/ai-orchestrator/app/routes/template_identity.py` (`SuggestIdentityRequest`, `SuggestIdentityResponse`); `services/ai-orchestrator/app/services/ai_client.py` (`suggest_template_identity`) \
  Pinned by: `services/ai-orchestrator/tests/test_template_identity_route.py` (`test_suggest_identity_returns_structured_suggestion`); `services/ai-orchestrator/tests/test_ai_client.py` (`test_suggest_template_identity_forces_tool_choice`, `test_suggest_template_identity_returns_parsed_tool_input`)
- **AI-IDENT-3.** A model failure answers 502 `AI suggestion failed`. An answer that stopped at a
  limit (AI-PROV-23) answers 502 `The AI's answer was too long and was cut off, so nothing was
  suggested. Enter the vendor and model yourself, or ask an administrator to raise the limit
  (AI_MAX_TOKENS, or the model's context window).` \
  Enforced in: `services/ai-orchestrator/app/routes/template_identity.py` (`suggest_identity`, `AI_SUGGESTION_FAILED_DETAIL`, `AI_SUGGESTION_CUT_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_template_identity_route.py` (`test_suggest_identity_502_when_ai_fails`); `services/ai-orchestrator/tests/test_structured_call_route.py` (`test_a_cut_call_is_one_request_one_sentence_and_nothing_stored`)
- **AI-IDENT-4.** A suggestion that does not fit the answer's schema answers 502
  `AI returned a malformed suggestion`. \
  Enforced in: `services/ai-orchestrator/app/routes/template_identity.py` (`suggest_identity`, `AI_SUGGESTION_MALFORMED_DETAIL`) \
  Pinned by: `services/ai-orchestrator/tests/test_template_identity_route.py` (`test_suggest_identity_502_when_ai_returns_malformed`)
- **AI-IDENT-5.** The `sections` the prompt carries leave out every password-typed
  field's `default`, the shared credential the template's devices inherit, which an
  admin's editor holds unmasked; a section that is not an object, a `fields` that is not
  a list, and a field that is not an object are dropped rather than sent unread, and the
  caller's sections are not changed (issue #1464). \
  Enforced in: `services/ai-orchestrator/app/services/ai_client.py` (`suggest_template_identity`, `_sections_for_identity_prompt`) \
  Pinned by: `services/ai-orchestrator/tests/test_ai_client.py` (`test_suggest_template_identity_never_sends_a_password_default`)

**Out of scope.** Saving the suggested identity, which is an ordinary template update
(`inventory.md`).

### 8.10 Daily token quota and usage reporting

**What it does.** An operator can cap how many AI tokens each user spends per UTC day;
users can see their own usage, and admins can read everyone's daily usage.

**Surfaces.** `services/ai-orchestrator/app/services/usage_repo.py`; routes `GET /quota`
and `GET /usage`.

**Rules.**

- **AI-QUOTA-1.** With `AI_DAILY_TOKEN_QUOTA` at 0 (the default) nothing is enforced and
  no usage row is written. \
  Enforced in: `services/ai-orchestrator/app/services/usage_repo.py` (`enforce_quota`, `record_usage`) \
  Pinned by: `services/ai-orchestrator/tests/test_usage_repo.py` (`test_enforce_quota_disabled_is_noop_even_over_usage`, `test_record_usage_disabled_writes_no_row`)
- **AI-QUOTA-2.** With a positive quota, a billable call (generate, both assistant routes,
  suggest-identity, recipe draft and refine, device plan draft and refine, the draft from a
  table unless it brings its own mapping, a template's proposal, both purpose
  routes) is refused with 429
  `{limit, used, remaining: 0, reset_at}` before the model is called once the user's input
  plus output tokens for the UTC day reach the limit; a call below the limit is allowed
  even if it then overshoots. \
  Enforced in: `services/ai-orchestrator/app/services/usage_repo.py` (`enforce_quota`) \
  Pinned by: `services/ai-orchestrator/tests/test_usage_repo.py` (`test_enforce_quota_at_limit_rejects_with_structured_body`, `test_enforce_quota_just_under_limit_allows_boundary`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_over_quota_returns_429_without_calling_provider`); `services/ai-orchestrator/tests/test_reservation_assistant_coverage.py` (`test_buffered_route_over_quota_raises_429`); `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_a_draft_books_its_tokens_whatever_became_of_the_plan`)
- **AI-QUOTA-3.** Recorded usage is the provider's reported input and output tokens; when
  both are zero, or are no counts (AI-PROV-24), a characters-divided-by-4 estimate (at least 1) of the text the route
  passes in (the request, plus the answer on every route but the purpose routes) is booked
  as output. Cache tokens are stored separately and never count
  toward the quota. \
  Enforced in: `services/ai-orchestrator/app/services/usage_repo.py` (`record_usage`, `get_today_total`) \
  Pinned by: `services/ai-orchestrator/tests/test_usage_repo.py` (`test_record_usage_books_provider_tokens`, `test_record_usage_falls_back_to_chars_over_four`, `test_record_usage_fallback_minimum_one`, `test_record_usage_asymmetric_zero_output_does_not_trigger_fallback`, `test_cache_tokens_excluded_from_quota_total`, `test_enforce_quota_ignores_cache_tokens`)
- **AI-QUOTA-4.** Usage is one row per user per UTC date, added to atomically with an
  insert-or-update. \
  Enforced in: `services/ai-orchestrator/app/services/usage_repo.py` (`add_tokens`); `services/ai-orchestrator/app/models/ai_usage.py` (`AIUsage`) \
  Pinned by: `services/ai-orchestrator/tests/test_usage_repo.py` (`test_add_tokens_inserts_then_increments`, `test_add_tokens_is_per_user`, `test_prior_day_usage_is_a_separate_total`)
- **AI-QUOTA-5.** A request that ends in an error after reaching the provider records the
  provider-reported tokens its calls spent: a generation that fails after its attempts, an
  assistant turn that is not stored (on either route, one that could not be saved included), a recipe run whose validator is
  unreachable or whose model call fails, a classification with no usable answer, a
  device plan or a template's proposal whose answer was cut or was not one whole call, and an
  identity or other single call whose answer had no usable tool call. Unlike AI-QUOTA-3
  there is no characters estimate: nothing known spent books nothing (an unreachable
  provider, for example). A failure to record them is AI-QUOTA-9. \
  Enforced in: `services/ai-orchestrator/app/services/usage_repo.py` (`record_failed_usage`, `usage_of`); `services/ai-orchestrator/app/services/llm_provider.py` (`AIError`); `services/ai-orchestrator/app/routes/generate.py` (`generate`); `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_discard_turn`); `services/ai-orchestrator/app/routes/recipes.py` (`_run_authoring`); `services/ai-orchestrator/app/routes/purpose_classification.py` (`_run_classification`); `services/ai-orchestrator/app/routes/template_identity.py` (`suggest_identity`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`answer_of_the_model`) \
  Pinned by: `services/ai-orchestrator/tests/test_usage_repo.py` (`test_record_failed_usage_books_reported_tokens`, `test_record_failed_usage_zero_or_none_books_nothing`, `test_record_failed_usage_disabled_quota_writes_no_row`, `test_tokens_that_cannot_be_booked_are_logged_and_the_session_goes_on`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_failed_after_repairs_meters_every_attempt`, `test_generate_ai_error_with_reported_usage_is_metered`, `test_generate_unreachable_provider_meters_nothing`); `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_buffered_rolled_back_turn_meters_tokens_spent`, `test_stream_rolled_back_turn_meters_tokens_spent`); `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_failed_draft_validator_unreachable_meters_the_attempt`, `test_failed_draft_ai_error_on_a_later_attempt_meters_earlier_attempts`); `services/ai-orchestrator/tests/test_purpose_classification_routes.py` (`test_preview_no_usable_distribution_meters_both_attempts`); `services/ai-orchestrator/tests/test_template_identity_route.py` (`test_suggest_identity_ai_error_with_reported_usage_is_metered`); `services/ai-orchestrator/tests/test_assistant_one_loop.py` (`test_a_failed_turn_leaves_no_row_books_its_tokens_and_logs_one_line`)
- **AI-QUOTA-6.** `GET /quota` answers the caller's own `{enabled, limit, used, remaining, reset_at}`
  for any signed-in user, also when over the limit, and is not gated on the provider. \
  Enforced in: `services/ai-orchestrator/app/routes/quota.py` (`get_quota`); `services/ai-orchestrator/app/services/usage_repo.py` (`get_status`) \
  Pinned by: `services/ai-orchestrator/tests/test_quota_route.py` (`test_quota_requires_auth`, `test_quota_disabled_reports_enabled_false`, `test_quota_reports_used_and_remaining`, `test_quota_works_when_over_limit`)
- **AI-QUOTA-7.** `GET /quota` returns `remaining` 0, never negative, when over. \
  Enforced in: `services/ai-orchestrator/app/services/usage_repo.py` (`get_status`) \
  Pinned by: `services/ai-orchestrator/tests/test_usage_repo.py` (`test_get_status_remaining_floors_at_zero_when_over`)
- **AI-QUOTA-8.** `GET /usage` is admin or superadmin only (a user gets 403, no token 401);
  it takes inclusive `start` and `end` UTC dates (default the last 30 days), answers 400
  when start is after end or the span exceeds 366 days, and lists one row per user per day
  ordered by date then user. \
  Enforced in: `services/ai-orchestrator/app/routes/usage.py` (`get_usage`, `_MAX_RANGE_DAYS`); `services/ai-orchestrator/app/services/usage_repo.py` (`query_usage`) \
  Pinned by: `services/ai-orchestrator/tests/test_usage_route.py` (`test_usage_requires_auth`, `test_usage_rejects_non_admin`, `test_usage_allows_admin_roles`, `test_usage_defaults_to_last_30_days`, `test_usage_rejects_start_after_end`, `test_usage_rejects_oversized_range`, `test_usage_lists_multiple_users`)
- **AI-QUOTA-9.** Recording a request's tokens is best effort on every billable route, after
  an answer and after an error: the request's own outcome stands. A failure is one ERROR
  line, `ai_usage_not_recorded`, with the user's id, the error's class, and the input and
  output tokens the quota is short of, never the database's text, and the session is rolled
  back so the rest of the request can use it (issue #2492). A route reads what it answers
  from its stored rows before it records, since that rollback expires them. \
  Enforced in: `services/ai-orchestrator/app/services/usage_repo.py` (`_book`, `record_usage`, `record_failed_usage`); `services/ai-orchestrator/app/routes/recipes.py` (`_run_authoring`) \
  Pinned by: `services/ai-orchestrator/tests/test_usage_repo.py` (`test_tokens_that_cannot_be_booked_are_logged_and_the_session_goes_on`); `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_a_draft_whose_tokens_cannot_be_booked_is_still_answered`); `services/ai-orchestrator/tests/test_assistant_unknown_write_route.py` (`test_a_stored_turn_whose_tokens_cannot_be_booked_is_answered_as_stored`); `services/ai-orchestrator/tests/test_assistant_turns_of_one_conversation_live_pg.py` (`test_tokens_that_postgresql_refuses_to_book_leave_the_turn_and_its_answer`)

**Out of scope.** No frontend page calls `GET /quota` or `GET /usage` at this commit.

### 8.11 Logging on AI paths

**What it does.** Logs record what happened without recording what the user typed or what
the model wrote, because either can carry credentials.

**Surfaces.** The ai-orchestrator logger calls named in the rules. The general redaction of
log extras is `operations-and-observability.md`.

**Rules.**

- **AI-LOG-1.** The assistant's question text and tool result bodies are never logged; the
  per-turn log records counts, lengths, token totals, and tool names. \
  Enforced in: `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_log_stored_turn`, `_finish_turn`); `services/ai-orchestrator/app/services/ai_client.py` (`_log_loop_reply`, `_closing_reply`, `_no_summary_answer`) \
  Pinned by: `services/ai-orchestrator/tests/test_reservation_assistant.py` (`test_question_text_not_logged`, `test_tool_call_names_logged_but_result_bodies_not_logged`); `services/ai-orchestrator/tests/test_ai_client.py` (`test_tool_loop_question_text_not_in_log_records`)
- **AI-LOG-2.** A malformed openai_compat tool-call argument is logged only by shape: tool
  name, length, decoder error position, and error class. \
  Enforced in: `services/ai-orchestrator/app/services/providers/openai_provider.py` (`_safe_json_loads`) \
  Pinned by: `services/ai-orchestrator/tests/test_openai_provider.py` (`test_safe_json_loads_malformed_never_logs_raw_content`, `test_safe_json_loads_type_error_has_no_error_position`)
- **AI-LOG-3.** A generation schema violation logs the errors' locations and types without
  the offending input, and the 502 detail is fixed text. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`generate_topology`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_schema_violation_never_leaks_offending_input`)
- **AI-LOG-4.** Provider exception text is logged server-side only: the generate,
  assistant, identity, recipe, and purpose routes answer fixed details. \
  Enforced in: `services/ai-orchestrator/app/services/generator.py` (`generate_topology`); `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_finish_turn`, `_log_failure`); `services/ai-orchestrator/app/routes/template_identity.py` (`suggest_identity`); `services/ai-orchestrator/app/routes/recipes.py` (`_run_authoring`); `services/ai-orchestrator/app/routes/purpose_classification.py` (`_run_classification`) \
  Pinned by: `services/ai-orchestrator/tests/test_generate.py` (`test_generate_bare_exception_never_leaks_text`); `services/ai-orchestrator/tests/test_recipes_routes.py` (`test_draft_502_on_ai_error_never_leaks_provider_text`); `services/ai-orchestrator/tests/test_purpose_classification_routes.py` (`test_preview_502_on_ai_error_never_leaks_provider_text`); `services/ai-orchestrator/tests/test_reservation_assistant_coverage.py` (`test_buffered_route_ai_error_maps_to_502_with_generic_detail`)
- **AI-LOG-5.** The identity route's malformed-suggestion branch logs only the failing
  fields' locations and error types, without the model's values, and its 502 detail is
  fixed text. \
  Enforced in: `services/ai-orchestrator/app/routes/template_identity.py` (`suggest_identity`) \
  Pinned by: `services/ai-orchestrator/tests/test_template_identity_route.py` (`test_suggest_identity_malformed_never_logs_or_returns_model_output`)
- **AI-LOG-6.** No error detail or tool result carries upstream exception text: the
  inventory summary and seed-read 503s are fixed text (AI-GEN-2, AI-CONV-3), the commit's
  port-lookup and validate 503s and its 502s name a status or an exception class or say an
  answer could not be read or did not come (AI-COMMIT-8, AI-COMMIT-11, AI-COMMIT-12), a config
  push records `request failed (<ExceptionClass>)`, `no answer from execution
  (<ExceptionClass>); ...`, or `not confirmed: execution answered HTTP <status>, ...`, an upload's PDF or archive parse error
  names the class, and a failed tool call's result (which reaches the model and
  `tool_calls[].error`) is `upstream service answered HTTP <status>`,
  `upstream service unreachable (<ExceptionClass>)`, the fixed sentence of AI-TOOL-18, or
  `tool failed (<ExceptionClass>)`, logged as `ai_tool_call_failed` with the tool, class,
  status, and the fixed reason of a body that cannot be used only. \
  Enforced in: `services/ai-orchestrator/app/routes/generate.py` (`_inventory_provider`); `services/ai-orchestrator/app/services/committer.py` (`_fetch_device_ports`, `_validate_topology_wireable`, `_push_config`, `commit_proposal`); `services/ai-orchestrator/app/services/extractor.py` (`_extract_pdf`, `_extract_tgz`); `services/ai-orchestrator/app/services/tools.py` (`dispatch`, `_http_error_message`, `_log_tool_failure`) \
  Pinned by: `services/ai-orchestrator/tests/test_tools.py` (`test_dispatcher_handles_httpx_failure`, `test_dispatcher_http_status_error_carries_no_url`, `test_dispatcher_unexpected_exception_carries_only_the_class`); `services/ai-orchestrator/tests/test_commit.py` (`test_commit_validate_5xx_fails_closed_with_503`, `test_commit_validate_transport_failure_fails_closed_with_503`, `test_commit_aborts_with_503_when_ports_fetch_hits_5xx`); `services/ai-orchestrator/tests/test_committer_error_paths.py` (`test_apply_configs_records_request_exception_as_failed`, `test_commit_unexpected_error_rolls_back_and_wraps_502`); `services/ai-orchestrator/tests/test_extractor.py` (`test_extract_pdf_raises_for_garbage`, `test_extract_tgz_invalid_archive_raises`); `services/ai-orchestrator/tests/test_generate.py` (`test_generate_503_when_inventory_summary_fails`)

**Out of scope.** Key-name redaction of log extras and the JSON formatter
(`operations-and-observability.md`).

### 8.12 Frontend surfaces

**What it does.** The browser offers AI controls only when the status route says AI is
usable (the topology editor's Use AI button stays on screen, disabled, with the reason
otherwise), renders proposals as reviewable ghost nodes, and turns structured refusals into
plain sentences.

**Surfaces.** `frontend/src/api/ai.ts`, `frontend/src/api/recipes.ts`,
`frontend/src/lib/errors.ts`, and the components named in each rule. The page Create with AI
has its rules in sections 8.15 (AI-PLAN-18 to AI-PLAN-25) and 8.17 (AI-TABLE-14 to AI-TABLE-20).

**Rules.**

- **AI-UI-1.** The topology editor's Use AI button follows the status. Until the status
  answers there is no button. When its request fails, or answers without saying whether
  AI is on, there is none either, and a strip under the toolbar says so: `Could not load
  the AI status.` with the reason, `AI features stay hidden until it loads.`, and Retry.
  The same strip stands where the template editor's Suggest with AI would, on the drivers
  page, and, for the reservation's owner, in the reservation dialog. When it reports
  `enabled`, the button opens the generate dialog (disabled while the canvas loads, and held with its
  reason while a restore holds a live edit's canvas, TOPO-UIFORK-6). Otherwise the
  button is shown disabled (`aria-disabled`, so it stays in the tab order, and with no
  click handler) with one reason as its hover text and its accessible description: for
  an admin or superadmin `AI is not set up. To turn it on, set AI_PROVIDER and AI_API_KEY
  or AI_BASE_URL in .env or on the HERD Configuration page (/config);
  docs/AI_PROVIDERS.md has the steps.`, or, when the status reports `degraded`, `AI is set
  up but its provider could not start. The ai-orchestrator log says why;
  docs/AI_PROVIDERS.md has the fixes.`; for any other role, or no account loaded, `AI is
  not available here. Ask an administrator to turn it on.` The assistant tab, recipe
  drafting, the template editor's Suggest with AI, and the purpose suggestion stay hidden
  while AI is off. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`useAIStatus`, `UseAIButton`); `frontend/src/components/topology-editor/UseAIButton.tsx` (`UseAIButton`); `frontend/src/lib/aiUnavailable.ts` (`aiUnavailableReason`, `AI_OFF_ADMIN_TEXT`, `AI_BROKEN_ADMIN_TEXT`, `AI_OFF_USER_TEXT`); `frontend/src/api/ai.ts` (`fetchAIStatus`); `frontend/src/components/ui/AIStatusFailure.tsx` (`AIStatusFailure`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.UseAIButton.test.tsx` (`when AI is enabled, is a plain enabled button that opens the generate dialog, with no reason`, `when AI is off, a %s sees it disabled with the reason for that role (status %j)`, `with no account loaded, the reason is the one for a regular user`, `when the status request fails, shows no Use AI button and says that the status could not be read; Retry brings it`); `tests/e2e/test_ai_feature_gate.py` (`test_use_ai_button_matches_status`); `frontend/src/test/components/failedReadTable.test.tsx` (`%s: said with its reason, never as absent, and Retry brings it`)
- **AI-UI-2.** The generate dialog disables Generate for an empty prompt, names each
  unwireable connection on a `topology_unconnectable` 422, shows the server detail on a
  503 (or a provider-neutral sentence) and on a 504 (or `The AI model did not answer in
  time. Retry the request.`, for a 504 without one, as a gateway's is; issue #2034),
  prefixes 400s with `Upload rejected:` and 502s with `AI proposal rejected:`, and on a
  429 says `Daily AI limit reached; it resets at <time>`, the quota's `reset_at`
  (AI-QUOTA-2) in the viewer's own time zone (`dailyAiLimitText`; a string or list detail,
  or the `message` of an object, is shown as text instead, and any other body reads `Daily AI limit reached`). Any other
  status, AI-UI-19's 422 apart, shows the server's reason through `errorDetail`, a string,
  an object's `message`, or a validation list; `Failed to generate topology` is only for an answer with no usable
  reason, and for no answer (issue #2338).
  Each unwireable connection reads `<role> to <role>`, each role through `isolated`
  (`formatUnconnectableDetail`), and the toast takes `BREAK_ANYWHERE_CLASS` (issue #1854).
  Known gap, see #2491. \
  Enforced in: `frontend/src/components/topology-editor/AIDialog.tsx` (`AIDialog`); `frontend/src/lib/errors.ts` (`formatUnconnectableDetail`, `dailyAiLimitText`, `errorDetail`); `frontend/src/lib/operatorText.ts` (`isolated`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/components/AIDialog.test.tsx` (`disables Generate when the prompt is empty`, `surfaces the server detail on a 503 and never names ANTHROPIC_API_KEY`, `falls back to a provider-agnostic 503 message when the body has no detail`, `names each unwireable connection on the structured 422`, `prefixes a 400 with Upload rejected (#1040)`, `says when the daily AI limit resets, in the person's own time zone, on a 429 (issue #2338)`, `says the daily AI limit is reached, with no time, on a 429 with %s (issue #2338)`, `shows the server's reason on %s (issue #2338)`, `keeps the fixed sentence for %s (issue #2338)`, `toasts the 502 upstream detail`, `toasts the service's 504 sentence when the model did not answer in time (issue #2034)`, `names the timeout when a 504 carries no detail, as a gateway's does (issue #2034)`); `frontend/src/test/lib/errors.test.ts` (`renders one 'source to target' line per pair under the message`, `holds a role name with a stray U+2069, an open isolate, or a separator inside its isolate (issue #1854)`, `dailyAiLimitText (issue #2338)`)
- **AI-UI-3.** `topologyUnconnectableDetail` narrows only a 422 whose detail has
  `error: topology_unconnectable`, a string `message`, and a `pairs` array whose every
  entry is an object with string `source_role`, `target_role`, `source_template`, and
  `target_template` (issue #1406); anything else is null and keeps the caller's plain
  fallback. \
  Enforced in: `frontend/src/lib/errors.ts` (`topologyUnconnectableDetail`, `formatUnconnectableDetail`) \
  Pinned by: `frontend/src/test/lib/errors.test.ts` (`narrows the structured 422 body`, `returns null for a different status carrying the same body`, `returns null for a plain-string detail`, `returns null when pairs is not an array`, `renders one 'source to target' line per pair under the message`, `the AI narrowers check every entry they format (issue #1406)`)
- **AI-UI-4.** A new proposal first ends a version preview or diff on screen
  (`topology.md`, TOPO-UI-40) and removes any earlier ghost nodes with every line on them,
  and is discarded with a
  toast when a role has no resolved device or a resolved device is on the canvas at that
  moment, whenever Generate was pressed;
  otherwise devices and elements are drawn as ghost nodes and edges marked `isProposal`. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`handleAIProposal`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorPage.AIProposal.test.tsx` (`rejects any stale proposal before rendering a new one`, `discards the proposal with a toast when a role has no resolved device`, `discards the proposal with a toast when a proposed device duplicates one already on the canvas (mixed-node canvas)`, `renders a ghost element node and a device-sourced ghost attachment edge`); `frontend/src/test/pages/TopologyEditorProposalNotSaved.test.tsx` (`a proposal is judged against the canvas as it is when it arrives, not when Generate was pressed`, `a proposal that arrives over a preview opened since ends the preview and lands on the live canvas`)
- **AI-UI-5.** In the proposal bar, Accept opens the commit dialog, Modify turns the ghosts
  into ordinary canvas items and closes the bar, and Reject removes them with every line on
  them. Until Modify nothing the editor sends holds any of them, and a review is no unsaved
  change (`topology.md`, TOPO-UI-39, issue #2228); the bar is hidden while a version
  preview or diff is on screen. A successful
  commit removes the ghosts and navigates to the new topology. In live edit of another
  user's reservation, Modify leaves out each proposed device the palette marks at that
  moment (`topology.md`, TOPO-UI-3, issue #2169), with every line on it, and places the
  rest; an error toast that stays until dismissed names the devices left out,
  `<owner_name> cannot see this device, so it was not placed: <name>` or, for several,
  `<owner_name> cannot see these devices, so they were not placed: <name>, <name>`
  (`The owner` for an empty or blank owner's name, `Unnamed device` for a blank device
  name, `Unknown device` for a missing one, never an id). With no answer in hand nothing
  is marked, so every device is placed and the draft's save decides (RES-FORK-4). A
  proposal is not judged when it arrives, nor on Accept, which books a reservation of the
  caller's own.
  Known gap, see #2244. \
  Enforced in: `frontend/src/pages/TopologyEditorPage.tsx` (`handleProposalAccept`, `handleProposalModify`, `handleProposalReject`); `frontend/src/stores/topologyStore.ts` (`acceptProposalNodes`); `frontend/src/lib/ownerDeviceAccess.ts` (`ownerCannotSeeProposedText`); `frontend/src/components/topology-editor/AIProposalBar.tsx` (`AIProposalBar`) \
  Pinned by: `frontend/src/test/pages/TopologyEditorOwnerDeviceAccess.test.tsx` (`Modify leaves a proposal's marked devices out, names them, and places the rest`, `Modify places a proposal whose devices the owner can see, with no refusal`, `Modify places every device of a proposal while %s`); `frontend/src/test/lib/ownerDeviceAccess.test.ts` (`names every device left out of a proposal, with words for a name it lacks`); `frontend/src/test/pages/TopologyEditorPage.AIProposal.test.tsx` (`accept opens the AI commit dialog with the pending proposal`, `modify accepts the ghost nodes for editing, shows a toast, and clears the proposal bar`, `reject removes the ghost nodes and clears the proposal bar`, `committing the AI proposal clears the proposal, rejects the ghost nodes, and navigates to the new topology`); `frontend/src/test/pages/TopologyEditorProposalNotSaved.test.tsx` (`Modify makes the next draft hold the items, without the mark`, `a line drawn to a proposed device is not sent, and Reject takes it off with the device`)
- **AI-UI-6.** The commit dialog defaults the name to `AI: <purpose> (<time>)`, refuses an
  end time not after the start time, and sends the proposal's elements and their
  attachment edges. The name input takes at most 100 UTF-16 units (`maxLength`), so never
  more characters than AI-COMMIT-2 allows, and the default fits in them: a long purpose
  is cut from its end, never inside a surrogate pair, and the prefix and the time are
  kept whole.
  Known gap, see #2347. Known gap, see #2404. \
  Enforced in: `frontend/src/components/topology-editor/AICommitDialog.tsx` (`CommitForm`, `defaultTopologyName`, `TOPOLOGY_NAME_MAX_LENGTH`) \
  Pinned by: `tests/unit/test_topology_name_bound_parity.py` (`test_ai_commit_dialog_holds_a_topology_name_to_cablings_bound`); `frontend/src/test/components/AICommitDialog.test.tsx` (`renders the commit form with a default topology name and device summary`, `keeps a short purpose whole`, `cuts a long purpose so the name fits in 100, keeping the prefix and the time`, `never splits a surrogate pair at the cut`, `limits the name input to 100 characters`, `toasts an error when end time is not after start time`, `forwards elements and their attachment edges in the commit body`)
- **AI-UI-7.** `aiCommitTopologyUnwireableDetail` narrows only a 422 with
  `error: topology_unwireable`, a string `message`, and an `invalid_edges` array whose
  every entry is an object with string `edge_id`, `source_role`, `target_role`, and
  `reason` (issue #1406); the dialog then lists each
  edge as `<role> to <role>: <reason in plain words>`. `aiCommitWindowConflictDetail`
  narrows only a 409 with `error: reservation_window_conflict`, a string `message`, and a
  `conflicts` list checked entry by entry as `windowConflictDetail` checks it
  (RES-CONFLICT-8); the dialog then toasts `Commit refused: <n> devices are booked in this
  window` followed by one `<device>: busy in this window, free from <time>` line per
  device, each named as the proposal names it and `Unknown device` when the proposal holds
  no such device, never by its id; the reservations sentence is not shown (issue #2140).
  Either is followed, on a line of its own, by the refusal's `topology_left` when that is
  text (AI-COMMIT-13, issue #2322). Any other failure is AI-UI-24's. Each role in a listed edge and each
  device name goes through `isolated`; `Unknown device` is fixed words and takes no
  isolate, as in the fork save toast (TOPO-UIFORK-9); both toasts take
  `BREAK_ANYWHERE_CLASS` (issue #1854). \
  Enforced in: `frontend/src/lib/errors.ts` (`aiCommitTopologyUnwireableDetail`, `aiCommitWindowConflictDetail`, `windowConflictLines`, `bookedInWindowText`); `frontend/src/lib/aiCommitFailure.ts` (`aiCommitFailure`, `withLeft`); `frontend/src/lib/edgeProblems.ts` (`invalidEdgeReasonText`, `INVALID_EDGE_REASON_TEXT`); `frontend/src/lib/operatorText.ts` (`isolated`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/components/AICommitDialog.test.tsx` (`toasts a plain-words per-edge list for a structured topology_unwireable 422`, `falls back to the generic detail toast for a non-topology_unwireable 422`, `shows the topology that was left after the lines of %s (issue #2322)`, `reads a structured refusal whose topology_left is %j as one that left nothing (issue #2322)`, `holds a role name with a stray U+2069, an open isolate, or a separator inside its isolate (issue #1854)`, `names a device lost to another booking by its proposed name, never its id (issue #2140)`, `names a refused device the proposal does not hold in words (issue #2140)`, `keeps the generic text for a 409 whose conflicts it cannot read (issue #2140)`); `frontend/src/test/lib/errors.test.ts` (`the AI narrowers check every entry they format (issue #1406)`); `frontend/src/test/lib/windowConflict.test.ts` (`reads the AI commit's structured relay`, `is null for %s`)
- **AI-UI-8.** The reservation detail modal shows the AI Assistant tab only when the status
  reports `enabled` and the caller owns the reservation, whatever the caller's role: the
  assistant's first turn reads the reservation with the caller's token and that read is
  owner-only (AI-CONV-1), so on anyone else's reservation every question would answer
  `Reservation not found` (issue #2064). The dialog stays mounted across reservations, so a
  tab left on the assistant shows Details on a reservation the caller does not own. \
  Enforced in: `frontend/src/components/reservations/ReservationDetailModal.tsx` (`ReservationDetailModal`) \
  Pinned by: `frontend/src/test/components/ReservationDetailModal.test.tsx` (`hides the AI assistant tab when the AI status is disabled`, `shows the AI assistant tab and renders it when AI is enabled`, `offers no AI assistant tab to a %s who does not own the reservation (issue #2064)`, `offers the AI assistant tab to its owner who is a %s (issue #2064)`, `shows Details, not an empty pane, when the assistant tab was open on the caller's own reservation and another user's opens (issue #2064)`)
- **AI-UI-9.** The AI Assistant tab is the multi-turn chat, the only assistant UI in the
  browser (issue #1338 deleted the single-shot form and its build flag); every turn goes
  through the streaming route, and the buffered route has no browser caller. Send stays
  disabled for an empty or whitespace-only question, the question is cut at 4000
  characters, Enter sends and Shift+Enter inserts a newline, and an answer that called
  tools shows a collapsible panel naming each call with its argument summary, duration,
  and error, and the iteration count; an answer that called none shows no panel. One turn
  at a time in a dialog: while a turn streams the input, Send, and Start new conversation
  are disabled, and the submit handler refuses a second turn. A dialog reopened while the
  previous one's turn still streams can ask on the same conversation. \
  Enforced in: `frontend/src/components/reservations/AIAssistantTab.tsx` (`AIAssistantTab`, `MAX_QUESTION_LENGTH`, `ChatBubble`, `turnInFlight`) \
  Pinned by: `frontend/src/test/components/AIAssistantTab.test.tsx` (`streams tokens then appends the final assistant message on send`, `keeps Send disabled for an empty or whitespace-only question`, `enforces the 4000-character question cap`, `sends with Enter and leaves Shift+Enter to the text box`, `renders the tool-calls panel with name, args, duration, error, and iterations badge`, `shows no tool-calls panel when the answer called no tools`, `disables the input and Start new conversation while a turn streams`, `refuses a second turn while one streams, even from an Enter that reaches the handler`)
- **AI-UI-10.** The chat streams, discards interim tokens on an `interim` status, keeps
  the conversation id in sessionStorage per reservation and resends it, sends none on the
  first turn and after Start new conversation, and resets the thread and forgets the id
  on a 404 that mentions the conversation. The tab stays mounted while the reservation
  dialog is open (one instance per reservation) and is hidden (`hidden`, so nothing in
  it is focusable or in the accessibility tree) when another tab is active, so the thread, a turn still streaming,
  and the conversation id survive a tab switch; mounting it sends no request. Closing the
  dialog unmounts it: a reopened dialog shows an empty thread with the kept conversation
  id under the input, and its next turn resends that id. Showing the tab again scrolls
  the thread to the latest message. Every reset of a reservation's conversation (Start
  new conversation, or the 404 reset) adds one to that reservation's reset count in
  sessionStorage. A turn stores the id it ends with only while sessionStorage still holds
  both the id and the reset count it held when the turn was sent (compare and set), so a
  turn sent before a reset never stores its id after it, whether or not an id was stored
  when it was sent and however many resets followed, and a turn still streaming when the
  dialog closed cannot replace a conversation the reopened tab started since; one
  reservation's reset does not touch another's turns. The tab that sent the turn, while
  still open, takes the id either way. When sessionStorage throws on reads, on writes, or
  on both, the tab keeps its conversation in memory: it resends the id it holds, and
  after a reset, with nothing stored before the failures began, its next turn sends none.
  The next turn sends the tab's id, else the stored one, read at send time, so an id an
  earlier dialog's turn stored after the reopened tab mounted is resent too; the label
  under the input and Start new conversation use the same choice, read at each render, so
  until the tab next renders (a keystroke, or showing the tab) the label can still say a
  new conversation will start.
  Known gap, see #2558. \
  Enforced in: `frontend/src/components/reservations/AIAssistantTab.tsx` (`AIAssistantTab`, `sessionStorageKey`, `storedConversationId`, `resetCountKey`, `storedResetCount`, `markReset`, `resetConversation`); `frontend/src/components/reservations/ReservationDetailModal.tsx` (`assistant-panel`); `frontend/src/api/ai.ts` (`streamReservationAssistant`) \
  Pinned by: `frontend/src/test/components/AIAssistantTab.test.tsx` (`streams tokens then appends the final assistant message on send`, `captures conversation_id and resends it on the second turn`, `Start new conversation resets the thread and the conversation id`, `shows a tool status while tools run and discards interim tokens`, `shows an error bubble and toasts on an error event mid-stream`, `keeps the conversation id per reservation across a remount and resends it`, `sends no conversation_id on the first turn or on the turn after Start new conversation`, `starts a fresh conversation after a 404 that names the conversation`, `continues a conversation whose id was stored after this tab mounted`, `keeps a reset conversation reset when an earlier mount's turn ends after Start new conversation`, `keeps the conversation a reopened tab started when an earlier mount's turn ends later`, `keeps Start new conversation when an earlier mount's turn sent with nothing stored ends after it`, `hands an earlier mount's turn sent with nothing stored to a reopened tab that never reset`, `a turn sent before a Start new conversation never stores its id after it, whatever was stored and whichever mount is open`, `keeps the reset after an expired conversation when an earlier mount's turn ends after it`, `keeps one reservation's Start new conversation from blocking another reservation's turn`, `keeps the chat working in memory, with no uncaught error, when sessionStorage throws on read, on write, or on both`); `frontend/src/test/components/ReservationDetailModalAssistant.test.tsx` (`shows a turn that finished while another tab was active and continues its conversation`, `keeps the thread across a tab switch after an answer`, `hides the mounted assistant from keyboard and assistive technology until its tab is shown`, `never shows one reservation's thread on another`, `scrolls the thread to the latest message when the assistant tab is shown again`); `tests/e2e/test_ai_chat_multi_turn.py` (`test_chat_tab_renders_thread_and_input`); `tests/e2e/test_tier2_playwright.py` (`test_assistant_stream_token_by_token`)
- **AI-UI-11.** A `pending_apply` in an answer, also on an incomplete turn, opens the
  review modal; its Confirm stays disabled until the dry-run job succeeds, and Cancel
  cancels the dry-run job. The reservation dialog keeps the pending apply and the answer
  with the id of the reservation whose turn produced them, drops both when the open
  reservation changes or the dialog closes, and shows the review modal only while that
  reservation's dialog is open: a turn that ends while the dialog is closed or shows
  another reservation never opens its review modal, then or later; one that ends while
  its own reservation's dialog is open, a reopened one included, opens it. \
  Enforced in: `frontend/src/components/reservations/ReservationDetailModal.tsx` (`AIApplyConfirmModal`); `frontend/src/components/reservations/AIApplyConfirmModal.tsx` (`AIApplyConfirmModal`) \
  Pinned by: `frontend/src/test/components/AIAssistantTab.test.tsx` (`surfaces pending_apply up to the parent`, `still opens the confirmation modal from pending_apply on an incomplete turn (issue #871)`, `hands each answer and its pending_apply to the parent, null when the answer has none`); `frontend/src/test/components/ReservationDetailModalAssistant.test.tsx` (`shows a dry run in the dialog of the reservation whose turn scheduled it`, `never shows a turn's dry run in another reservation's dialog, or after its own reopens`); `frontend/src/test/components/AIApplyConfirmModal.test.tsx` (`disables Confirm until the dry-run succeeds`, `Confirm POSTs to the confirm endpoint and closes`, `Cancel button cancels the dry-run job and closes`, `shows the transcript with simulated badges once the dry-run succeeds`)
- **AI-UI-12.** The drivers page shows "Draft with AI" only when the status reports both
  `enabled` and `recipe_authoring`. \
  Enforced in: `frontend/src/pages/admin/DriversPage.tsx` (`DriversPage`) \
  Pinned by: `frontend/src/test/pages/DriversPage.test.tsx` (`hides Draft with AI when recipe authoring is off`, `hides Draft with AI when AI itself is unconfigured`, `shows Draft with AI and opens the panel when the flag is on`); `tests/e2e/test_recipe_panel_gate.py` (`test_draft_with_ai_button_matches_status`)
- **AI-UI-13.** The recipe panel refuses to upload a draft that failed validation, and
  uploads a passing one through inventory's driver upload with connection type
  Hypervisor under the admin's own token. \
  Enforced in: `frontend/src/components/admin/RecipeDraftPanel.tsx` (`RecipeDraftPanel`); `frontend/src/api/recipes.ts` (`recipePackageFile`) \
  Pinned by: `frontend/src/test/components/RecipeDraftPanel.test.tsx` (`blocks approve for a draft that failed validation`, `approve uploads the package as a Hypervisor driver`, `downloads the generated package as a named zip file`)
- **AI-UI-14.** The template editor shows Suggest with AI only when the status reports
  `enabled`. Its success toast, `Suggested: <vendor>, <model> (confidence: <level>)`, puts
  the vendor and the model, an AI answer the typed template name steers, through
  `isolated` and takes `BREAK_ANYWHERE_CLASS`; the Vendor and Model fields take the raw
  text (issue #1854). \
  Enforced in: `frontend/src/pages/TemplateEditorPage.tsx` (`useAIStatus`, `handleSuggestIdentity`); `frontend/src/lib/operatorText.ts` (`isolated`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/pages/TemplateEditorPage.editflow.test.tsx` (`shows the Suggest with AI button only when AI is enabled`, `hides Suggest with AI when the status reports disabled`, `applies the suggested vendor/model/part_number and toasts a success summary`, `holds a suggested vendor and model with a stray U+2069, an open isolate, or a separator inside their isolates (issue #1854)`)
- **AI-UI-15.** The create-reservation modal calls the purpose preview only when the status
  reports `purpose_classification`, after a 700 ms pause once the purpose reaches 12
  characters or a topology is chosen, keeps only the latest answer, and shows a muted
  message on failure without blocking submit. \
  Enforced in: `frontend/src/hooks/usePurposeSuggestion.ts` (`usePurposeSuggestion`, `PURPOSE_SUGGESTION_DEBOUNCE_MS`); `frontend/src/components/reservations/CreateReservationModal.tsx` (`useAIStatus`) \
  Pinned by: `frontend/src/test/hooks/usePurposeSuggestion.test.tsx` (`makes no call when disabled, even with qualifying purpose text`, `calls after the debounce once purpose reaches 12 characters`, `triggers on a selected topology alone, regardless of purpose length`, `cancels a stale in-flight call: only the latest response is kept regardless of resolve order`); `frontend/src/test/components/CreateReservationModalPurposeSuggestion.test.tsx` (`renders nothing and calls nothing when purpose_classification is off`, `shows a muted Suggestion unavailable message on a failed preview call and never blocks submit`)

- **AI-UI-16.** Before sending, the generate dialog drops a file whose extension the server
  does not accept or that is over 5 MB, stops at 5 files, and skips a file already picked
  (same name and size); a 400 is shown as `Upload rejected: <detail>`. A dropped file's
  name in its toast (`Unsupported file type: <name>`, `<name> exceeds 5 MB limit`) goes
  through `isolated` (`containedText` of it between U+2068 and U+2069; CONVENTIONS,
  Toasts), and the toast takes `BREAK_ANYWHERE_CLASS`; a picked file's name in the list
  sits in a `<bdi>` holding `containedText` of it and carrying `BREAK_ANYWHERE_CLASS`;
  the list line is `truncate`, so it never wraps and the class has no effect there (issue
  #1854). \
  Enforced in: `frontend/src/components/topology-editor/AIDialog.tsx` (`handleFilesPicked`, `ACCEPTED_EXTENSIONS`); `frontend/src/lib/operatorText.ts` (`isolated`, `containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/components/AIDialog.test.tsx` (`checks picked files client-side before sending (#1040)`, `prefixes a 400 with Upload rejected (#1040)`); `frontend/src/test/components/AIDialog.test.tsx` (`a refused file whose name holds %s is named inside its isolate, the sentence around it exact (issue #1854)`, `a picked file whose name holds a stray U+2069, an open isolate, and a separator is listed with the name contained in its <bdi> (issue #1854)`)
- **AI-UI-17.** The commit dialog's default window is one to five hours from now, and it
  offers "Apply device configs" only when a resolved device has a non-empty config, with a
  label saying it needs admin or a manage grant on each device (execution's rule). \
  Enforced in: `frontend/src/components/topology-editor/AICommitDialog.tsx` (`CommitForm`) \
  Pinned by: `frontend/src/test/components/AICommitDialog.test.tsx` (`defaults the window to one to five hours from now`, `offers Apply device configs only when a resolved device has a non-empty config`)
- **AI-UI-18.** Withdrawn (issue #1338): it described the single-shot tab, which never
  sent a conversation id; that tab was deleted, and when the chat sends or omits the id
  is AI-UI-10.
- **AI-UI-19.** On a `topology_mixed_types` 422 the generate dialog shows the server's
  message and one `TYPE: template, template` line per type; `topologyMixedTypesDetail`
  narrows only a 422 whose detail has `error: topology_mixed_types`, a string `message`,
  and a `groups` array whose every entry is an object with a string `topology_type` and
  string lists `roles` and `templates` (issue #1406). Each template name goes through
  `isolated` (`formatMixedTypesDetail`), so none breaks its line or reorders the list, and
  the toast takes `BREAK_ANYWHERE_CLASS` (issue #1854). \
  Enforced in: `frontend/src/components/topology-editor/AIDialog.tsx` (`AIDialog`); `frontend/src/lib/errors.ts` (`topologyMixedTypesDetail`, `formatMixedTypesDetail`); `frontend/src/lib/operatorText.ts` (`isolated`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/components/AIDialog.test.tsx` (`names the templates per type on the mixed-types 422 (#1038)`); `frontend/src/test/lib/errors.test.ts` (`narrows the structured 422 body`, `returns null for the unconnectable 422 and a plain string`, `renders the message then one line per type`, `the AI narrowers check every entry they format (issue #1406)`, `holds a template name with a stray U+2069, an open isolate, or a separator inside its isolate (issue #1854)`)
- **AI-UI-20.** A turn the assistant refuses before the stream opens shows one sentence in
  an error bubble and the same sentence in a toast, and starts no conversation: 503 the
  server's detail, so the tab says that AI is not configured only when the server said so
  (`AI orchestrator is not configured`), else, for an empty body, an HTML body, or any
  other body with no usable detail, `The assistant could not be reached; try again` (issue
  #2337); 404 `Reservation not found` (or, when the detail mentions the conversation, the
  AI-UI-10 reset with `Conversation expired; starting a new one`); 429 AI-UI-2's sentence
  for it (`dailyAiLimitText`, issue #2338); 422 and 502 the server's detail (else
  `Question was rejected`, `Assistant failed`); 504 `Assistant timed out; try again`; and
  any other status, a 413 included, `Failed to ask the assistant`. A 401 is first handled as
  apiClient handles one: the client's single-flight session refresh (`freshTokenOfSameAccount`,
  shared with every other request of the tab) and ONE retry of the turn with the new
  token. A second 401 fails the turn with no further refresh, and a failed refresh fails
  it as well, ending the session the way it ends for every other call (a refused
  refresh signs the session out; any other refresh failure keeps the tokens); either
  way the turn shows `Failed to ask the assistant`. The turn belongs to the account that
  asked, as every request does (IAM-UI-2 in `identity-and-access.md`): after a sign-out or
  a change of account its stream is closed, no further frame is shown or stored, and the
  turn says nothing.
  Known gap, see #2595. \
  Enforced in: `frontend/src/components/reservations/AIAssistantTab.tsx` (`AIAssistantTab`, `pushErrorBubble`); `frontend/src/api/ai.ts` (`AssistantStreamError`, `streamReservationAssistant`, `streamSetupError`); `frontend/src/lib/errors.ts` (`dailyAiLimitText`); `frontend/src/api/client.ts` (`freshTokenOfSameAccount`) \
  Pinned by: `frontend/src/test/components/AIAssistantTab.test.tsx` (`maps each pre-stream refusal to its sentence in the error bubble and the toast`, `toasts a mapped message on a pre-stream 503`, `says the assistant could not be reached for a 503 with %s (issue #2337)`, `starts a fresh conversation after a 404 that names the conversation`, `refreshes an expired session once and shows the answer`); `frontend/src/test/api/aiStream.test.ts` (`refreshes once on a 401 and retries the stream with the new token`, `shares one refresh between two streams that both got a 401`, `signs the session out and fails the turn with the 401 when the refresh is refused`, `keeps the tokens and fails the turn when the refresh errors without a refusal`, `retries at most once: a second 401 fails the turn with no second refresh`, `does not refresh on any other refusal`, `to %s, the stream is closed and nothing more is passed on`, `by new tokens of the same account, the turn goes on to its end`, `a stream that breaks off after it says nothing; before it, the turn fails`, `a 401 whose refresh returns another account is not sent again, and the turn is dropped`, `an answer %i that arrives after it is dropped, with no refresh`, `the answer to the one retry is dropped too when the account changes while it is out`, `a finished turn no longer watches the signed-in account`, `a turn asked with nobody signed in fails with its 401 and asks for no refresh`)

- **AI-UI-21.** The generate dialog has `Start time` and `End time` inputs
  (`datetime-local`) that default as the commit dialog's do, one and five hours after
  now (`defaultWindowInputs`), rendered only while the dialog is open (the page's other
  dialogs carry fields of the same names); untouched defaults start again from now each
  time the dialog opens, and after a successful generate the times start again from
  defaults, typed or not. Generate refuses an empty time (`Enter a start time and an end
  time`) and an end not after the start (`End time must be after start time`) in the
  dialog and sends nothing; with the bounds `GET /status` reports as
  `generation_window` (AI-PROV-5) it also refuses, in AI-GEN-1's order and with its
  sentences, a start more than the grace before now, a start later than now plus the
  ahead bound, and a window longer than the cap, exactly each bound passing and 0
  disabling the ahead bound and the cap (a status without the field leaves those to the
  service). Otherwise it sends both as ISO instants with the prompt; `generateTopology`
  sends the two times together or neither (issue #1948). A 409 from generate shows the
  service's own sentence as text (AI-GEN-4, AI-RESOLVE-2). The commit dialog's form is
  keyed by the proposal it shows and by each opening, so no state outlives either: each
  opening starts from the proposal's `window`, or from defaults counted from that moment
  when the proposal has none, with a fresh name, purpose, and config choice, and a new
  proposal arriving while one is pending replaces the form. While either time differs
  from that window it shows `Devices were chosen for the earlier window; the new window
  is checked when you commit.`; while neither does, the availability check and the
  commit carry the proposal's own instants, so the reservation books exactly the window
  the devices were chosen for. The commit judges the window it is sent (the issue's
  default for open question 3). The editor page drops the pending proposal with its
  ghost nodes whenever a new proposal arrives, so a new one that is then discarded
  leaves no stale proposal bar or commit proposal behind. \
  Enforced in: `frontend/src/components/topology-editor/AIDialog.tsx` (`AIDialog`); `frontend/src/lib/generationWindow.ts` (`generationWindowRefusal`, `startAheadText`); `frontend/src/components/topology-editor/AICommitDialog.tsx` (`AICommitDialog`, `CommitForm`, `proposalNumber`, `WINDOW_CHANGED_NOTE`); `frontend/src/pages/TopologyEditorPage.tsx` (`handleAIProposal`); `frontend/src/lib/localDateTimeInput.ts` (`defaultWindowInputs`, `toLocalInputValue`); `frontend/src/api/ai.ts` (`generateTopology`) \
  Pinned by: `frontend/src/test/components/AIDialog.test.tsx` (`fills the times with the commit dialog's defaults (issue #1948)`, `sends both times with the prompt as instants (issue #1948)`, `refuses %s in the dialog and sends nothing (issue #1948)`, `refuses an empty time in the dialog and sends nothing (issue #1948)`, `refreshes untouched default times on each opening and keeps typed ones (issue #1948)`, `starts fresh default times after a successful generate, even from typed ones (issue #1948)`, `refuses %s with the service's sentence and sends nothing`, `sends %s`, `leaves the ahead bound and the cap to a status that disables them`, `names an ahead bound that is not whole days in seconds`, `shows the service's 409 sentence as text instead of a generic failure (issue #1948)`, `renders no time fields while closed, so the page holds one Start time (issue #1948)`); `frontend/src/test/lib/generationWindow.test.ts` (`the past grace passes at the bound and refuses one millisecond older`, `the ahead bound passes at the bound and refuses one millisecond later`, `the cap passes at the cap and refuses one millisecond longer`, `checks in the service's order: past, then ahead, then the cap`, `0 disables the ahead bound and the cap, never the grace`); `frontend/src/test/api/ai.test.tsx` (`sends no time for %s`, `sends both times when both are given`); `frontend/src/test/components/AICommitDialog.test.tsx` (`starts the times from the window the devices were chosen for`, `says the devices were chosen for the earlier window while either time differs`, `commits the changed window as instants`, `a proposal with no window starts from the defaults and never shows the note`, `commits the proposal's own instants while the times are untouched`, `a second proposal arriving while the first is pending shows its own window, untouched`, `a second proposal arriving while the dialog is open replaces the window and drops the note`, `a window changed and then cancelled is the proposal's window again on the next opening`, `a proposal with no window counts its defaults from each opening, not the first`); `frontend/src/test/pages/TopologyEditorPage.AIProposal.test.tsx` (`a discarded second proposal also clears the first one's bar and commit proposal (issue #1948)`)
- **AI-UI-22.** After a commit, the dialog's toast is `Topology and reservation created`
  only when every device's config result is `success`, or `skipped` without an error.
  Otherwise it is an error toast that stays until dismissed: a first line
  `Topology created, but ` followed by one clause per kind present, in this order and
  joined by `; `, then a colon: `<n> device config(s) failed to apply` for `failed`,
  `<n> device config(s) could not be confirmed and may have been applied, so check it
  (them)` for `unknown`, and `<n> device config(s) was (were) not attempted before the
  time limit` for a `skipped` result with an error (AI-COMMIT-16, AI-COMMIT-17, AI-COMMIT-20; issues
  #2042, #2066). Only a `failed` result is called failed: a push with no answer, with
  one that could not be read, or with an error that does not say what was done (AI-COMMIT-23)
  may have been applied, and a device left unattempted was not. Then one line per result of those
  kinds, in the same order, `<role>: <reason>`, the proposal role and the result's
  `error`, or `no reason given` when the error is missing or blank, each through
  `isolated`, at most five lines and then `and <n> more`; the toast takes
  `BREAK_ANYWHERE_CLASS`. Each kind of outcome the toast counts is one entry of
  `CONFIG_PROBLEM_KINDS`. \
  Enforced in: `frontend/src/components/topology-editor/AICommitDialog.tsx` (`CommitForm`); `frontend/src/lib/aiCommitConfigToast.ts` (`commitConfigProblemText`, `CONFIG_PROBLEM_KINDS`, `CONFIG_NO_REASON_TEXT`, `CONFIG_PROBLEM_MAX_LINES`); `frontend/src/lib/toastUntilDismissed.ts` (`toastErrorUntilDismissed`); `frontend/src/types/ai.types.ts` (`DeviceConfigResult`) \
  Pinned by: `frontend/src/test/lib/aiCommitConfigToast.test.ts` (`is null when every device applied or had no config`, `names each failed device by role with its reason, after the count, and leaves out the others`, `says one device config in the singular`, `gives a fixed reason when the error is %j`, `lists at most five devices, then how many more`, `holds a role or a reason with a newline, a direction control, or markup inside its isolate`, `never calls a push with no answer failed, and says to check it`, `names the devices the time limit left unattempted, but not one with no config`, `joins every kind present in a fixed order, with the device lines in the same order`); `frontend/src/test/components/AICommitDialog.test.tsx` (`names each failed device config's role and reason in a toast that stays until dismissed`, `calls onCommitted with the successful response`); `frontend/src/test/components/AICommitDialogConfigResults.test.tsx` (`does not call a push with no answer failed`, `names a device the time limit left unattempted, but not one without a config`, `keeps the success toast when every device applied or had no config`, `keeps the failed sentence for a push execution refused`)
- **AI-UI-23.** When a commit settles, whether it succeeded or failed, the topology and
  reservation lists are read again, since a commit that ends in an error may have booked a
  reservation or left a topology (AI-COMMIT-11, AI-COMMIT-12). The dialog does not wait for
  the read. \
  Enforced in: `frontend/src/api/ai.ts` (`useAICommit`) \
  Pinned by: `frontend/src/test/api/ai.test.tsx` (`reads the topology and reservation lists again after a commit that %s`)
- **AI-UI-24.** The commit dialog says that a commit failed, or was refused, only when the
  server said so (issue #2321). What it says of each answer, the structured refusals of
  AI-UI-7 apart:

  | The answer | What the dialog says | Stays |
  |---|---|---|
  | none (a network error, a timeout or a cancel in the browser), or a 2xx it cannot use (not JSON, or without a text `topology_id`, a text `reservation_id`, and a list of objects `config_results`) | the outcome is not known | yes |
  | a 502 with a sentence in its `detail`: the service's own | the sentence as it is, since it says itself what failed, was booked, or may be | yes |
  | a 5xx with no sentence: a gateway's own 502, 503, or 504, or a 500 the service did not write | the outcome is not known | yes |
  | a 4xx, or a 503 with a sentence | `Commit failed: <detail>`, or `Commit failed` with no sentence | when the detail holds AI-COMMIT-13's statement |
  | another 5xx with a sentence: a save relayed with its status (AI-COMMIT-11) | `Commit failed: <detail>` | when the detail holds AI-COMMIT-13's statement |
  | any other status (1xx, 3xx) | the outcome is not known | yes |

  The outcome is not known reads `No usable answer came back, so the topology and the
  reservation may have been created, and the commit may still be running. Wait a few minutes,
  then look on the Reservations page, and for <name> on the Topologies page, before you
  commit again.`, `<name>` being the topology's name through `isolated`. The commit does not
  stop because the browser stopped waiting, which it does 1,900 s after the click
  (`MODEL_LIMIT_MS`), the longest limit of any write. \
  Each failure is shown in the dialog itself (`role="alert"`, above its buttons) until the
  next commit is sent or the dialog closes, and in a toast: an open dialog covers the toasts
  and keeps them from being clicked. A toast that stays lasts until it is dismissed, on
  whatever page the person goes to look at; the others end after the usual four seconds. The
  statement is known in a text by `TOPOLOGY_LEFT_WORDS`. The dialog stays open with what was
  typed. A failure of a token refresh after the commit's 401 is judged as the refresh's own
  answer, so one with no answer reads as not known though nothing was made. \
  Enforced in: `frontend/src/lib/aiCommitFailure.ts` (`aiCommitFailure`, `commitOutcomeUnknown`, `isAICommitAnswer`, `toastAICommitFailure`, `TOPOLOGY_LEFT_WORDS`); `frontend/src/components/topology-editor/AICommitDialog.tsx` (`CommitForm`, `showFailure`); `frontend/src/lib/removalOutcome.ts` (`REFUSES_WITH_4XX_OR_503`); `frontend/src/lib/toastUntilDismissed.ts` (`toastErrorUntilDismissed`) \
  Pinned by: `frontend/src/test/lib/aiCommitFailure.test.ts` (`says that a commit failed only when the server said so, for every status`, `does not know the outcome after %s`); `frontend/src/test/components/AICommitDialog.test.tsx` (`toasts the backend detail when commit fails`, `keeps a 502's own sentence until dismissed and never calls it a failure itself (issues #2260 and #2321)`, `says that the outcome is not known, and where to look, after %s (issue #2321)`, `says that the commit failed after %s, and the toast ends by itself (issue #2321)`, `keeps a plain refusal that left the topology until dismissed (issue #2322)`, `drops what the last commit said when the next one is sent (issue #2321)`, `shows the lines of a failure as lines, breakable anywhere, in the dialog (issue #2321)`); `tests/e2e/test_ai_commit_outcome_playwright.py` (`test_a_commit_whose_answer_is_lost_says_where_to_look_until_dismissed`)

**Out of scope.** The Purpose Review page and the Classify now button are reservations
callers (`reservations.md`, RES-PURPOSE-9 to RES-PURPOSE-15).

### 8.13 AI generation evaluation harness

**What it does.** A maintainer can measure how often generated proposals turn out to be
wireable on a seeded lab, to tell whether a change to generation helps, and how many of the
secrets that a description names a model proposes as something other than a password
(AI-NEW-5).

**Surfaces.** `tests/ai_eval/` (`make ai-eval`); scoring in `tests/ai_eval/scoring.py`.

**Rules.**

- **AI-EVAL-1.** Each live suite skips unless `HERD_AI_EVAL=1`, and no gate or CI job sets
  it; none asserts a pass rate. \
  Enforced in: `tests/ai_eval/test_generate_eval.py` (`test_generate_topology_wireability`); `tests/ai_eval/test_template_proposal_eval.py` (`test_what_a_real_model_proposes`) \
  Pinned by: `tests/unit/test_ai_eval_opt_in.py` (`test_eval_suite_skips_at_module_level_unless_opted_in`, `test_eval_suite_never_asserts_a_pass_rate`, `test_no_workflow_sets_the_opt_in_or_runs_the_target`, `test_only_the_ai_eval_recipe_sets_the_opt_in_and_no_target_depends_on_it`)
- **AI-EVAL-2.** The harness builds its throwaway canvas with the committer's device node
  and device-to-device edge shapes, skipping element edges. \
  Enforced in: `tests/ai_eval/scoring.py` (`build_canvas_data`) \
  Pinned by: `tests/unit/test_ai_eval_scoring.py` (`test_build_canvas_data_top_level_keys_match_committer`, `test_build_canvas_data_node_shape_matches_committer`, `test_build_canvas_data_edge_shape_matches_committer`, `test_build_canvas_data_skips_element_edges_and_dangling_roles`)
- **AI-EVAL-3.** A run passes only when validate reports no invalid edge and the proposal
  meets the prompt's minimum device and edge counts. \
  Enforced in: `tests/ai_eval/scoring.py` (`classify_run`) \
  Pinned by: `tests/unit/test_ai_eval_scoring.py` (`test_classify_run_all_valid_and_minimums_met`, `test_classify_run_no_path_fails`, `test_classify_run_below_minimum_devices_fails_even_with_no_invalid_edges`, `test_classify_run_below_minimum_edges_fails`)
- **AI-EVAL-4.** Of a proposed template the harness counts, among the fields that hold a word its
  description names as a secret, those proposed as another type than `password`, those of them
  that `secret` leaves open too, and the words no field has. \
  Enforced in: `tests/ai_eval/scoring.py` (`score_template_proposal`) \
  Pinned by: `tests/unit/test_ai_eval_scoring.py` (`test_a_secret_proposed_as_plain_text_is_counted_and_so_is_one_left_open`, `test_the_template_descriptions_are_ten_and_each_names_a_secret`)

**Out of scope.** Scoring the assistant, recipes, or classification.

### 8.14 Settings wiring

**What it does.** Every ai-orchestrator setting an operator can change in `.env` actually
reaches the container.

**Surfaces.** `docker-compose.yml` (the `ai-orchestrator` service's `environment:` block),
`.env.example`, `services/ai-orchestrator/app/config.py`.

**Rules.**

- **AI-CONF-1.** Each ai-orchestrator Settings field is passed by base compose as
  `${VAR:-default}` with the Settings default, or is exempt (`db_schema` and the four
  service URLs); every active `AI_` key in `.env.example` is wired. \
  Enforced in: `docker-compose.yml` (`AI_PROVIDER`, `AI_DAILY_TOKEN_QUOTA`) \
  Pinned by: `tests/unit/test_compose_settings_wiring.py` (`test_every_settings_field_is_wired_or_exempt`, `test_wired_compose_defaults_match_settings_defaults`, `test_no_stale_exemptions`, `test_every_active_ai_env_example_key_is_wired_to_ai_orchestrator`)
- **AI-CONF-2.** `AI_GENERATE_MAX_REPAIRS` outside 0 to 5,
  `AI_RESOLVER_CANDIDATES_PER_TEMPLATE` outside 1 to 50, and
  `AI_RESOLVER_MAX_SEARCH_STEPS` below 1, and `RESERVATION_START_GRACE_SECONDS`,
  `RESERVATION_MAX_DURATION_SECONDS`, or `RESERVATION_MAX_START_AHEAD_SECONDS` below 0
  (read here for AI-GEN-1 and AI-GEN-18), and `AI_STRUCTURED_CALL_TIMEOUT_S`,
  `AI_STRUCTURED_DEADLINE_S`, or `AI_COMMIT_CONFIG_DEADLINE_S` at or below 0 are refused at
  startup. \
  Enforced in: `services/ai-orchestrator/app/config.py` (`Settings`) \
  Pinned by: `services/ai-orchestrator/tests/test_config.py` (`test_generation_and_resolver_knobs_out_of_range_are_refused`, `test_generation_and_resolver_knobs_accept_their_bounds`)

**Out of scope.** The config service's editor for these values (`operations-and-observability.md`).

### 8.15 Device plans: the assistant for administrators

**What it does.** An administrator describes or pastes up to 50 devices of one existing
template. The model fills in rows, HERD rehearses them against inventory, the person reads
the whole plan, types the passwords the template asks for, and confirms it, and only then
are the devices created, with the person's own rights. Creates only: no route here changes
or deletes a device (ADR 0020, issue #2592).

**Surfaces.** Routes `POST /admin/plans`, `POST /admin/plans/{id}/refine`,
`POST /admin/plans/{id}/again`, `POST /admin/plans/{id}/confirm`, `GET /admin/plans`, and
`GET /admin/plans/{id}` (`services/ai-orchestrator/app/routes/device_plans.py`). The order
of the steps is in `services/ai-orchestrator/app/services/device_plan_flow.py`. The page is
Create with AI, `/admin/create-with-ai` (`frontend/src/pages/admin/CreateWithAIPage.tsx`), and
its rules are AI-PLAN-18 to AI-PLAN-32.

**Rules.**

- **AI-PLAN-1.** With `AI_ADMIN_ASSISTANT_ENABLED` off (the default) every route answers 403
  `The AI assistant for administrators is disabled`, before authentication and to an admin
  as well. `GET /status` reports the setting as it is under `admin_assistant`. \
  Enforced in: `services/ai-orchestrator/app/routes/device_plans.py` (`require_admin_assistant`, `ADMIN_ASSISTANT_DISABLED_DETAIL`); `services/ai-orchestrator/app/main.py` (`ai_status`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_every_route_is_refused_while_the_setting_is_off`, `test_the_setting_switched_off_between_the_review_and_the_confirm`, `test_the_status_says_whether_the_assistant_is_on`); `tests/integration/test_admin_assistant_devices.py` (`test_the_plans_are_refused_while_the_setting_is_off`)
- **AI-PLAN-2.** With the setting on, only an admin or superadmin may call the routes. Every
  request the feature sends goes to inventory with the bearer token of the request being
  served, never the internal token and never a stored one: a confirm uses the confirm's
  token. So inventory judges the role again, and nobody creates what they could not create
  by hand. \
  Enforced in: `services/ai-orchestrator/app/routes/device_plans.py` (`the_person`); `services/ai-orchestrator/app/services/device_plan_inventory.py` (`_headers`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_a_user_is_refused_on_every_route_and_a_superadmin_is_not`, `test_every_request_carries_the_callers_own_token_and_never_the_internal_one`); `services/ai-orchestrator/tests/test_device_plan.py` (`test_no_module_of_the_plans_reads_the_internal_token_or_names_its_header`); `tests/integration/test_admin_assistant_devices.py` (`test_a_user_is_refused_and_inventory_refuses_a_users_token_too`)
- **AI-PLAN-3.** Drafting and refining need a configured provider (503) and check the daily
  quota (429) before inventory or the model is asked; reading, confirming, and planning the rest again
  need neither. The tokens are booked as soon as the model has answered, so a draft that
  makes no plan is booked too. \
  Enforced in: `services/ai-orchestrator/app/routes/device_plans.py` (`require_provider`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`draft`, `refine`, `answer_of_the_model`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_only_drafting_and_refining_need_a_provider`, `test_a_draft_books_its_tokens_whatever_became_of_the_plan`, `test_a_booking_that_fails_does_not_fail_a_refinement`)
- **AI-PLAN-4.** A plan of devices is made only on a template a device can be created from, a
  stored one or the one the plan creates (AI-NEW-19): type
  `device`, neither vendor nor model `unknown`, and sections that name their fields.
  Another is refused with 422 `template_not_usable` before the model is asked. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan.py` (`usable_template_fields`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_a_template_no_device_can_be_made_from_is_refused_before_the_model`, `test_a_template_that_cannot_be_read_ends_the_draft_before_the_model`)
- **AI-PLAN-5.** The model gets the template's name, its fields without the password fields
  and without any default, and the person's text after `redact_command_text`. It never gets a
  stored or typed credential. The mask knows a credential by the keyword before it and hides
  everything from there to the end of the line; the answer's `masked_lines` names the lines
  it cut. It is a heuristic: the passwords in a column of a table separated by commas or
  tabs are not masked (section 13). The text is neither stored nor logged, but the
  explanation, or a value under a plain field, can repeat a part of it that was not masked. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan.py` (`masked_text`, `model_fields`, `build_draft_tool`, `user_message`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan.py` (`test_the_mask_cuts_from_a_credential_to_the_end_of_its_line`, `test_the_model_never_hears_of_a_password_field_or_of_a_default`, `test_a_field_of_no_known_type_counts_as_a_password`); `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_no_credential_reaches_the_model_a_stored_row_or_a_log_line`, `test_the_lines_the_mask_cut_are_named_and_the_rest_of_them_is_lost`, `test_a_field_that_became_a_password_is_not_sent_to_the_model`)
- **AI-PLAN-6.** The model has one tool, `draft_devices`, which fills rows and does nothing
  else. Its answer is taken whole or not at all: an answer of another shape, an unknown
  field, a value that is no text, number, or boolean (`answer_unreadable`), a value under a
  password field's key in any case (`answer_held_a_password`), no device (`no_devices`), or
  more than 50 (`too_many_devices`) makes no plan, and nothing is left out without a word.
  A reply cut at the token limit is refused (`answer_cut`) whatever it holds, since a cut
  list can read as a shorter one. So is a reply with a second call, of this tool or of
  another name, one whose call gives a key twice in one object (section 13), and one whose
  stop reason is neither `tool_use` nor `end_turn` (`answer_unreadable`). Text beside the one call is not read. A value of the wrong kind for
  its field stays, and the rehearsal refuses its row. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan.py` (`read_answer`); `services/ai-orchestrator/app/services/ai_client.py` (`draft_devices`, `_one_whole_call`); `services/ai-orchestrator/app/services/structured_reply.py` (`whole_reply`); `services/ai-orchestrator/app/services/providers/openai_provider.py` (`_input_fault`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_an_answer_that_is_no_list_of_devices_makes_no_plan`, `test_fifty_devices_fit_and_a_reply_cut_at_the_token_limit_is_never_a_shorter_plan`, `test_a_reply_that_is_not_one_whole_list_is_never_a_shorter_plan`, `test_only_a_reply_that_ended_by_itself_is_a_whole_list`, `test_an_odd_row_is_shown_whole_with_inventorys_judgment`, `test_no_text_the_model_wrote_or_read_can_cause_a_write`); `services/ai-orchestrator/tests/test_device_plan.py` (`test_a_long_explanation_is_cut_and_a_value_of_the_wrong_kind_is_kept`); `services/ai-orchestrator/tests/test_structured_call.py` (`test_a_reply_that_gives_a_key_twice_is_not_one_whole_call`, `test_two_equal_calls_are_one_only_where_a_repeat_says_no_more`); `services/ai-orchestrator/tests/test_openai_provider.py` (`test_a_fault_of_the_arguments_is_reported_beside_an_honest_call`)
- **AI-PLAN-7.** Each row marks a name or value that does not occur in the person's own text
  as it is written, one with a space at an end, and one with characters that do not show; it
  names the fields the template fills, the required ones with no value, and the password
  fields that wait for the person. \
  A value occurs only as whole words, in the same case. White space, `; | = < >`, brackets,
  quotation marks, commas, colons, and apostrophes end a word; `.`, `!`, and `?` do at its
  end. A comma does not in a number, whatever sign or unit stands beside it (`1,000`,
  `-1,500`, `0,5mm`, `1,000.50`, `1,500-9,000`, `1,500,VLAN 20`), nor a thin space or one
  that does not break between groups of three digits; nor a colon between two numbers
  (`10:22`, `10:22pm`), before a number after a date or a word with a slash
  (`2026-12-31T10:22`, `Ethernet1/1:3`), or where a word has several (`00:11:22`,
  `fe80::1`); nor an apostrophe, or a backtick, between two letters or digits; nor the
  brackets of a pattern of names (`leaf[01-40]`, `10.0.0.[1-5]`) or of a version (`9.3(10)`,
  `15.2(7)E3`). Every other character joins: 22 is not in `leaf-22` or `eth1/22`, `leaf-01`
  not in `leaf-01-old`, and neither end is in `10.0.0.1-10.0.0.9`. The one exception is an
  address before its prefix length (`10.0.0.1/24`). \
  In doubt a value is marked, though the person wrote it: two numbers with a comma alone
  between them (`10,20`), or a row that starts `10,200,leaf-01`. Some parts of a longer
  whole the rule cannot tell, and they carry no mark: digits grouped by a plain space
  (`1 000`) are read as two numbers, `USD1,500` and `0,5,rack 4` as cells of a list,
  `31Dec10:22` as a name and a port, and `10.0.0.(1-5)` as an address and a remark. \
  A value with no mark that the text or remark holds is there as one run of characters, with
  no letter or digit right before or right after it. That bound is necessary and not
  sufficient: 1 stands so in `1,500`. The pairs in
  `services/ai-orchestrator/tests/data/values_in_a_text.json` hold the cases it cannot see. \
  A refinement marks a value that is in neither the remark nor, by the earlier plan's marks,
  the text before it. So a value the remark writes for one device loses its mark on every
  row that holds it. The mark says nothing of the row or the field the person meant. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan.py` (`plan_rows`, `value_marks`, `KnownText`, `word_ends`, `occurs_in`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan.py` (`test_a_value_is_found_where_a_word_begins_and_ends_with_it`, `test_a_short_value_is_not_looked_for_at_every_character`, `test_a_value_is_in_the_text_only_as_it_is_written`, `test_a_value_shown_as_the_persons_own_stands_alone_in_the_text`, `test_a_refinement_knows_what_either_text_held`, `test_a_value_the_text_held_anywhere_stays_known`, `test_spaces_at_the_ends_and_characters_that_do_not_show_are_marked`, `test_a_row_names_what_the_template_fills_what_is_missing_and_what_waits`)
- **AI-PLAN-8.** Every plan is rehearsed before it is stored, by inventory's own dry run of
  its device import with `create_only=true` (INV-BULK-31), or, for devices on a template the plan
  creates, by the rehearsal of both together (AI-NEW-21), carrying a fixed stand-in for each
  password nobody has typed; only the function that builds that body knows the stand-in. A
  row inventory refuses keeps its reason and is never sent by a confirm. A row its database
  did not judge says that it could not be checked, not that it was refused; what stopped the
  check is not known there, so a busy database is named as an example only. Another
  rehearsal at the same time is no cause of that: inventory runs them one after the other
  (INV-BULK-33). When the rehearsal gets no
  answer, an unreadable one, or a refusal of the whole request, no plan is stored and the
  answer is 502 `list_not_checked`, for a 401 too, since the page answers a 401 by sending
  the request again. For any other refusal the message holds inventory's own sentence, ended
  with a period where it has none, and then that no plan was made. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_rehearsal.py` (`rehearse_devices`, `_rehearsed`, `_why_refused`, `_not_checked`); `services/ai-orchestrator/app/services/device_plan_bodies.py` (`rehearsal_items`); `services/ai-orchestrator/app/services/device_plan_results.py` (`read_report`, `is_database_failure`, `NOT_REHEARSED_TEXT`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_a_draft_is_rehearsed_stored_and_answered_and_creates_nothing`, `test_a_row_the_busy_database_did_not_judge_is_not_said_to_be_refused`, `test_no_plan_is_made_of_a_list_that_was_not_checked`, `test_a_rehearsal_refused_whole_says_so_and_makes_no_plan`); `services/ai-orchestrator/tests/test_device_plan.py` (`test_the_stand_in_is_put_into_a_copy_for_the_rehearsal_only`)
- **AI-PLAN-9.** What a plan shows is stored once and never changes, but that its confirm
  removes the explanation (AI-PLAN-16). A refinement is a new plan that names the one it
  came from in `from_plan_id`, in the list too. The fingerprint covers everything the review
  shows and the write sends but the typed passwords and the explanation, which inventory is
  never sent; so it can be computed again from a confirmed plan too. Where a plan from a table
  came from is covered (AI-TABLE-11), and so are the template a plan creates (AI-NEW-18) and its groups (AI-NEW-29); the
  fingerprint of a plan that has no `source_table`, `new_template`, or `new_groups` leaves that
  out, so the plans stored before any of them existed keep theirs. A confirm computes it
  from the stored plan, and one that names another is 409 `another_plan`. A plan that was
  refined since can still be confirmed, and writes itself. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan.py` (`PlanContent`, `fingerprint`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`confirm`, `content_of`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan.py` (`test_the_fingerprint_changes_with_every_part_of_the_content_and_every_part_of_a_row`, `test_a_plan_from_a_text_keeps_the_fingerprint_it_was_stored_with`); `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_a_refinement_is_a_new_plan_and_the_old_one_stays_as_it_was`, `test_a_plan_that_was_refined_writes_only_itself`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_a_plan_reads_back_exactly_as_it_was_shown`, `test_a_plan_altered_in_the_database_is_not_written`, `test_the_migration_keeps_every_stored_plan_and_counts_it`)
- **AI-PLAN-10.** A route ends its database transaction before it waits for the model or for
  inventory, so no pooled connection is held meanwhile. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`draft`, `refine`, `again`, `rehearse_and_store`, `confirm`, `_write_devices`, `_write_template`, `_tell_of_a_changed_template`, `settle`); `services/ai-orchestrator/app/services/device_plan_template_flow.py` (`plan_template`); `services/ai-orchestrator/app/services/device_plan_group_flow.py` (`plan_groups`); `services/ai-orchestrator/app/services/device_plan_group_steps.py` (`_read_ids`, `_create`, `_fill`, `_store_end`); `services/common/herd_common/read_transaction.py` (`end_read_transaction`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_no_connection_is_held_while_the_model_or_inventory_is_waited_for`, `test_many_drafts_at_once_leave_the_pool_to_others`)
- **AI-PLAN-11.** A confirm goes in this order: the fingerprint; the counts of `writes`
  (AI-NEW-14); the template again, or the driver of a new one (AI-NEW-12), refused
  with 409 `template_changed` when its name or `updated_at` is another and `template_gone`
  when it was deleted; the passwords; the mark, a compare-and-swap from `open` to
  `confirmed` with the person, the time, and the step that is about to be sent (AI-NEW-7),
  committed; one import with `create_only=true`, built from the stored rows the rehearsal
  accepted and never sent twice, and before it, in a plan that creates its template, that
  template's own step (AI-NEW-22). The import names the template by the id and the `updated_at`
  that were read for the review and are part of the plan's fingerprint, or that were read back of a
  new one, so inventory refuses each row whose template is another one or was changed since, in the
  transaction that creates the device (INV-BULK-34): the devices before the change are `created`,
  the rest `refused` with that reason, and planned again (AI-PLAN-15) they stand on the template as
  it is then. The rehearsal names none. Then the results are stored with the step's end, and the steps of its
  groups follow, in a plan that creates any (AI-NEW-29). Every refusal before the mark leaves the plan open and writes nothing. A confirm of a plan that
  is confirmed already, also at the same moment, writes nothing and answers what became of
  the first. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`confirm`); `services/ai-orchestrator/app/services/device_plan_store.py` (`mark_confirmed`); `services/ai-orchestrator/app/services/device_plan_inventory.py` (`send_import`, `TemplateRead`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_a_confirm_sends_the_stored_rows_with_the_typed_passwords_once`, `test_a_second_confirm_writes_nothing_and_answers_the_first`, `test_a_template_that_changed_since_the_review_stops_the_confirm`, `test_a_template_changed_after_the_confirm_read_it_gets_no_device`, `test_the_devices_name_the_template_as_it_was_reviewed_and_not_as_it_is_read_later`, `test_a_confirm_in_another_ones_way_is_refused_and_writes_nothing`, `test_the_record_names_the_person_before_the_write_is_sent`, `test_a_plan_swept_away_during_its_confirm_is_not_written`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_two_confirms_at_the_same_moment_send_one_import`, `test_a_confirm_beside_a_refinement_of_the_same_plan`); `tests/integration/test_admin_assistant_devices.py` (`test_a_described_list_becomes_devices_after_the_confirm_and_not_before`, `test_a_plan_whose_template_changed_or_that_is_not_the_one_shown_is_not_written`, `test_a_browser_that_leaves_during_the_confirm_finds_the_whole_result_later`); `tests/integration/test_admin_assistant_tables.py` (`test_a_template_changed_while_its_devices_are_written_gets_no_more_of_them`)
- **AI-PLAN-12.** The person types each password the template requires and has no default
  for: one value for every row, or a row's own, which wins. The value goes into the
  confirm's body, its memory, and the import's body, and nowhere else. A confirm with one
  missing or empty is 422 `password_missing`, naming fields and rows; one for a field or a
  row the plan does not ask for is 422 `unknown_password_field`. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_bodies.py` (`confirmed_items`); `services/ai-orchestrator/app/schemas/device_plan.py` (`ConfirmPlanRequest`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan.py` (`test_no_write_is_built_while_a_password_is_missing`); `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_a_confirm_with_a_password_missing_or_unknown_writes_nothing`, `test_no_credential_reaches_the_model_a_stored_row_or_a_log_line`, `test_a_nul_in_a_typed_password_is_refused_without_the_value`)
- **AI-PLAN-13.** After a confirm each row says one of: `created`; `refused`, with
  inventory's reason; `not_known`; `not_tried`, for a row the rehearsal refused and for every
  row of a request that was refused whole or never sent. `outcome_of` (AI-COMMIT-23) judges
  the request, and the report judges its rows only when it answers exactly the rows sent:
  another number, order, or name, or a field of another type, makes every row `not_known`.
  Nothing is rolled back. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_results.py` (`results_of_import`, `read_report`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_a_write_refused_whole_or_never_sent_was_not_tried`, `test_a_report_with_a_field_of_the_wrong_shape_is_never_read_as_created`, `test_a_report_under_a_failure_status_is_not_believed`, `test_a_lost_answer_is_settled_by_reading_the_names`, `test_a_name_taken_after_the_review_is_a_refused_row_and_that_device_stays`); `tests/integration/test_admin_assistant_devices.py` (`test_a_name_taken_between_the_review_and_the_confirm_keeps_its_device`)
- **AI-PLAN-14.** ai-orchestrator settles a row that is `not_known`, at the end of the
  confirm and again each time the plan is opened, for at most 30 seconds each time. It first
  lists the template's devices, newest first, until one is older than the moment they were sent
  (the confirm, or in a plan that creates its template the mark of the devices' step), which finds
  what the plan created in a request or two, and then reads the device of exactly each name
  left, one after the other. A name that cannot be read ends that opening, and the next one
  begins after it, so every row is reached in the end; a list that cannot be read leaves every
  name to be read by itself. A device the confirming person created from then on is this
  plan's; any other device of the name refuses the row. With none, a row the report rejected
  for a failure of inventory's database is refused with that reason (such a row is stored only
  when inventory's connection was lost while it committed, since a device and its default group
  are one transaction there), and a row whose answer was lost stays `not_known`. A plan that
  is `confirmed` for longer than the import's own 120 seconds (AI-NEW-23 for one with two steps)
  reads as `done` with its rows `not_known`, since the first read after that, the list's too, closes it (AI-NEW-8); until
  then it reads as `confirmed`. A row that is known is never overwritten,
  so a reader and the confirm can end in either order. The list of plans settles nothing and
  reads the counts stored with each plan, never the rows or results of a plan that is
  `open` or `done`. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_results.py` (`settled`, `merged`, `is_database_failure`, `results_of_stopped`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`settle`, `_look_up`); `services/ai-orchestrator/app/services/device_plan_inventory.py` (`devices_since`, `find_device`); `services/ai-orchestrator/app/services/device_plan_store.py` (`results_now`, `outcomes_now`, `store_results`, `close_if_stopped`, `page`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_a_device_of_another_person_or_an_earlier_time_is_never_called_this_plans`, `test_a_row_rejected_for_the_database_is_read_again_before_it_is_called_refused`, `test_a_name_that_cannot_be_read_leaves_the_row_not_known_until_it_can`, `test_the_name_is_looked_for_page_by_page_until_the_list_ends`, `test_a_confirm_that_stopped_reads_as_not_known_after_the_imports_own_timeout`); `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_a_lost_answer_of_500_rows_is_settled_by_the_list_of_the_template`, `test_rows_one_opening_did_not_reach_are_reached_by_a_later_one`, `test_a_plan_that_stopped_between_the_mark_and_the_results_is_settled`, `test_a_list_that_cannot_be_read_leaves_each_name_to_be_read_by_itself`, `test_the_list_counts_as_the_plan_does_in_every_state`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_the_list_never_reads_the_rows_or_the_results`, `test_a_reader_and_the_confirm_settle_one_plan_in_either_order`, `test_results_and_a_close_at_the_same_moment_keep_what_is_known`, `test_two_writers_of_one_plans_results_take_turns`, `test_inventorys_reason_for_an_unknown_row_outlives_a_reader_that_knows_less`); `tests/unit/test_import_database_reasons_parity.py` (`test_both_services_hold_the_same_three_texts`)
- **AI-PLAN-15.** `POST /admin/plans/{id}/again` makes a new plan of the rows that ended
  `refused` or `not_tried`, without the model and without tokens, on the template as it is
  now, and rehearses it. It is 409 while the plan is not done, when no such row is left, and
  when a value's field is no longer a plain field of the template. A line of a table HERD
  refused for its count of cells is no such row (AI-TABLE-12). What the rest of a plan that creates
  its template stands on is AI-NEW-24. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`again`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_the_devices_not_created_make_a_new_plan_without_the_model`, `test_a_plan_with_nothing_left_or_of_another_person_makes_no_other`, `test_a_value_whose_field_is_gone_is_not_planned_again`)
- **AI-PLAN-16.** Only the person who made a plan refines it, confirms it, or plans its rest
  again, and only they read it while it is open; every admin reads a confirmed one. Anything
  else is 404 `plan_not_found`. A plan nobody confirmed is gone 24 hours after it was made,
  for every route at once and from the table at the sweeper's next run; a confirmed one is
  kept, since HERD has no audit log. The assistant's explanation is stored with an open plan
  alone: the update that marks the plan confirmed empties it, before the write is sent, so
  no other admin reads it in any state and it is not kept. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_store.py` (`readable`, `own`, `page`, `mark_confirmed`, `delete_expired`); `services/ai-orchestrator/app/tasks/conversation_sweeper.py` (`_sweep_plans`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_another_admin_reads_confirmed_plans_and_no_open_one`, `test_the_explanation_is_its_owners_until_the_confirm_and_nobodys_after`, `test_an_open_plan_is_gone_after_its_day_and_a_confirmed_one_is_kept`); `services/ai-orchestrator/tests/test_device_plan.py` (`test_a_failed_sweep_of_plans_is_logged_by_its_class_and_ends_quietly`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_the_list_is_newest_first_and_pages`)
- **AI-PLAN-17.** An `update` or `skip` in inventory's report means that the create-only mode
  was not honored. In a rehearsal it makes no plan and answers 502 `create_only_not_honored`,
  naming the devices. After a confirm the row says `changed_existing`, the plan's `problem`
  names the devices, and an error is logged. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_rehearsal.py` (`_reasons`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`_write_devices`); `services/ai-orchestrator/app/services/device_plan_results.py` (`changed_names`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_a_rehearsal_that_would_change_a_device_is_an_error_of_the_whole_plan`, `test_a_write_that_changed_a_device_is_told_loudly`)

- **AI-PLAN-18.** The page is Create with AI, `/admin/create-with-ai`, under Administration,
  for an admin or superadmin (IAM-UI-7). Its menu entry shows only while `GET /status` says
  `admin_assistant: true`; when the status cannot be read, the menu says so, with Retry, in
  its place. Opened by its address while the feature is off, the page says that it is off and
  asks nothing of the plans. With `enabled: false` it still reads, confirms, and plans the
  rest again, and holds Draft plan and Refine plan with the reason of AI-UI-1. \
  Enforced in: `frontend/src/lib/adminNav.ts` (`visibleAdminNav`, `NavFeature`); `frontend/src/components/layout/AppLayout.tsx` (`AppLayout`); `frontend/src/pages/admin/CreateWithAIPage.tsx` (`CreateWithAIPage`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPage.test.tsx` (`opened while admin_assistant is %s it says that the feature is off and asks nothing of the plans`, `with no AI provider nothing is drafted or refined, and a plan is still read and confirmed`); `frontend/src/test/components/AppLayout.test.tsx` (`Create with AI is not in the menu while %s`, `a status that could not be read is said in the menu, and Retry brings the link`, `a plain user has no such link and the status is not asked for them`); `tests/e2e/test_create_with_ai_playwright.py` (`test_the_page_is_not_there_for_a_user_and_says_that_it_is_off`)
- **AI-PLAN-19.** A draft sends the picked template, the topology type, and the text as typed.
  Only templates of AI-PLAN-4 are offered, but for sections that cannot be read, which the
  service refuses. One sentence beside each box the model reads, tied to the box, says what not to paste into it. A text
  over the service's limit is never cut: the page says so and sends nothing. A sign-in that
  ends within 735 seconds is renewed before a draft or a refinement is sent, since one that
  ends meanwhile costs the tokens and makes no plan (AI-PLAN-8). `masked_lines` are named on
  the plan, with their text only while the page still has it and the plan is open.
  Known gap, see #2636. \
  Enforced in: `frontend/src/components/admin/device-plans/DraftPlanForm.tsx` (`DraftPlanForm`); `frontend/src/components/admin/device-plans/PlanText.tsx` (`ModelTextBox`); `frontend/src/lib/devicePlans.ts` (`NO_SECRETS_TEXT`, `canBePlanned`, `isSendable`); `frontend/src/api/devicePlans.ts` (`DRAFT_NEEDS_TOKEN_MS`); `frontend/src/api/client.ts` (`keepSignedInFor`); `frontend/src/components/admin/device-plans/PlanReview.tsx` (`MaskedLines`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPage.test.tsx` (`sends the template, the topology type, and the text as typed, and shows the stored plan`, `offers only templates a device can be created from`, `warns beside each box the model reads, tied to the box`, `does not cut a text over the limit: it says so and sends nothing`, `names the lines the mask cut, with their text while the page has it, and by number after`, `the text of one draft is never shown as another plan's`, `a sign-in that %s is renewed first, once`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_draft_that_makes_no_plan_says_why_and_an_invented_value_is_marked`)
- **AI-PLAN-20.** The page shows every row and every value of the stored plan, as text and
  never shortened, by name and never by id: the values all rows hold alike, marks included,
  once above the list, the rest in it. Nothing of the list scrolls sideways or is cut, from
  1024 pixels up, whatever the plan holds: a device's own values stand in one cell, each under
  its label, in as many lines as they need, and its name and what inventory said of it stay in
  view beside them. It words each mark of AI-PLAN-7, what the template
  fills, what is missing, a whole number the browser rounds, and the rehearsal's reason. A
  row the rehearsal took reads `Accepted by inventory`: no word calls a row right. A stored
  text stands in a box of its own and is announced as a value, which no word of the page is
  (`PAGE_WORDS`), so a value that is the text `missing` never reads as a missing one. The
  text above an open plan's list says that `not found in the text` asks for a look, that the
  person may have typed the value all the same, and that a value without the mark can still
  be wrong, and on a refined plan what a note about a remark means; no mark holds the button. The assistant's explanation stands apart, labeled as
  its words, to its person while the plan is open. Names that differ only in case are
  pointed at. A refined plan names the plan it was made from by its time and marks each
  value and row that plan had not, and names the rows gone. A name or value that came in with a
  remark, of this refinement or an earlier one, carries no mark on any row while the plans go
  on holding it (AI-PLAN-7), and the page cannot tell which row the remark meant; so every row
  that holds it says so. Where a plan before had it marked, the row says that it was not found
  in the earlier text, unless it was there already and got the value in the refinement that
  took the mark off. Every other row says that the assistant put the value on it, and on how
  many rows it did then, or that a later refinement did. A value that was not in the first text
  is never without both a mark and such a note. For that the page reads
  the plans before back to the first draft, 50 at most. When one of them is gone, or there are
  more, it says from which plan on it knows; when the reading fails, that nothing is marked.
  In the list, an open plan that a plan of the
  same page of the list came from reads `replaced by a later plan`. \
  Enforced in: `frontend/src/components/admin/device-plans/PlanRows.tsx` (`PlanRows`); `frontend/src/components/admin/device-plans/StoredText.tsx` (`StoredText`, `Notes`); `frontend/src/components/admin/device-plans/PlanReview.tsx` (`PlanReview`); `frontend/src/components/admin/device-plans/EarlierPlans.tsx` (`EarlierPlans`); `frontend/src/hooks/useEarlierPlans.ts` (`useEarlierPlans`); `frontend/src/api/devicePlans.ts` (`useEarlierDevicePlans`, `EARLIER_PLANS_MAX`); `frontend/src/components/admin/device-plans/PlanList.tsx` (`PlanList`); `frontend/src/lib/devicePlans.ts` (`PAGE_WORDS`, `planColumns`, `cellOf`, `planChanges`, `valueBefore`, `remarkNotes`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPage.test.tsx` (`shows every row, every value, and every mark, the values all rows share once`, `shares a value only when every row has it with the same marks, and never in a plan of one row`, `says what the template fills, with its default, and of a password only that it does`, `renders nothing the model or inventory wrote as markup, and reads odd keys as keys`, `shows names and never an id, in the list, on a plan, and in a failed read`, `a confirmed plan of another person is read, with who made it, and offers nothing`, `marks each value and row the plan before had not, names the rows gone, and the plan by its time`, `says of an unchanged value that lost its mark that only the remark holds it`, `says that nothing is marked when the plan before is gone, and the plan can still be confirmed`, `a plan of the rest names no created device as gone`, `a whole number the browser rounds is said not to be shown exactly`, `two whole numbers the browser rounds alike are not the same for every device, and a rounded default says so`, `asks the browser to keep a value's spaces, wrap it, isolate its direction, and never clip it`, `names that differ only in case are pointed at`, `the list tells an open plan from the one that replaced it, and calls no confirmed one replaced`, `shows the assistant's words to the person who reviews the plan, and to nobody after`); `frontend/src/test/pages/CreateWithAIPageTruth.test.tsx` (`a stored text that is %j changes nothing the page says, and is read as a value`, `the page puts no word of its own among the values that is not in that list, and none reads as a value`, `an empty stored text is said, since its box would show nothing`, `no word of the page calls a row right: one that inventory took says that`, `a mark that an earlier refinement took off is still told on the plan after it`, `follows them back to the first draft, and reads each once`, `says how far back it knows when an earlier one is gone, and marks what it can`, `reads no more than its bound, and says so`); `frontend/src/test/lib/devicePlans.test.ts` (`every value of every row is in exactly one of the two parts`, `an unmarked value that was marked in any plan before is told, and so is every other one that was not in the first text all along`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_plan_is_seen_whole_at_every_width`, `test_a_draft_that_makes_no_plan_says_why_and_an_invented_value_is_marked`)
- **AI-PLAN-21.** Only the button `Create <n> devices`, which for a plan with a new template
  names that too (AI-PLAN-30), sends a confirm, for the plan on
  screen, by its id and fingerprint, once for a double click; Enter in a password box sends
  nothing. `<n>` leaves out the rows the rehearsal refused, and at 0 there is no button. While
  a refinement or a confirm is out the button is held, and until the plans before an open one
  are read or could not be, since what changed is not marked before that. A refined plan replaces the old one on
  screen and takes nothing over that was typed for it. A person who leaves the plan while its
  refinement is out and opens it again can confirm it: it is still exactly what it shows
  (AI-PLAN-9). \
  Enforced in: `frontend/src/hooks/useConfirmPlan.ts` (`useConfirmPlan`); `frontend/src/components/admin/device-plans/PlanActions.tsx` (`ConfirmBar`); `frontend/src/components/admin/device-plans/PlanReview.tsx` (`PlanReview`); `frontend/src/pages/admin/CreateWithAIPage.tsx` (`DevicePlans`); `frontend/src/hooks/useOneSend.ts` (`useOneSend`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPage.test.tsx` (`sends the plan's id and fingerprint and the typed password, once for a double click`, `no other control of the page sends a confirm`, `while a refinement is out nothing can be confirmed, and then only the plan that replaced the list`, `while a confirm is out nothing of the plan can be changed or refined`, `a plan whose every row was refused has no button to create anything`, `another tab confirmed the plan: this one's confirm shows what became of the first`, `the plan was refined in another tab: this tab still confirms what it shows and nothing else`); `frontend/src/test/pages/CreateWithAIPageTruth.test.tsx` (`holds the button until they are read, frees it when they cannot be, and a Retry holds nothing again`, `does not hold the button for good`, `the count on the button is of the rows, whatever the plan counts`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_list_is_drafted_refined_confirmed_once_and_its_rest_planned_again`)
- **AI-PLAN-22.** A typed password lives in the state of the review alone: not in the address,
  browser storage, the query or mutation cache, a log, or a toast. It is cleared when the
  confirm ends, however it ends, and when the page is left. One box for each waiting field
  serves every device; a device can be given boxes of its own, named by its row, since two
  names can read alike, and one of those left empty
  holds the button, since the service would take the common password for it. No box cuts what
  is pasted into it. The boxes ask password managers to leave them alone; a browser may still
  offer to save what was typed. \
  Enforced in: `frontend/src/hooks/useConfirmPlan.ts` (`useConfirmPlan`); `frontend/src/components/admin/device-plans/PlanPasswords.tsx` (`PlanPasswords`); `frontend/src/api/devicePlans.ts` (`useConfirmDevicePlan`); `frontend/src/api/oneTimeSecret.ts` (`useOneTimeSecretRequest`); `frontend/src/lib/devicePlans.ts` (`missingPasswords`, `confirmBody`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPage.test.tsx` (`is nowhere but in its box, and nowhere at all after the end: %s`, `is forgotten when the page was left before the confirm ended, and the end is told`, `one box serves every row, a row can have its own, and a refused row is asked for none`, `a device gives its own password up again`, `asks password managers to leave each box alone`); `frontend/src/test/pages/CreateWithAIPageTruth.test.tsx` (`two devices whose names read alike can be told apart where a password is given to one`, `a device named like the words of the box for all has a box of its own that reads otherwise`); `frontend/src/test/lib/devicePlans.test.ts` (`a field keyed like an inherited member is asked for, and sent as its own entry`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_list_is_drafted_refined_confirmed_once_and_its_rest_planned_again`)
- **AI-PLAN-23.** After a confirm each row says its result with its reason, and the plan's
  `problem` stands above the counts as an error. A plan being written is read again by itself
  until it is done, after a failed read too (AI-PLAN-25). `Look again`, shown to every reader while a row is not known,
  reads the plan (AI-PLAN-14), and `Plan the rest again` asks for AI-PLAN-15 and shows the
  new plan. \
  Enforced in: `frontend/src/components/admin/device-plans/PlanReview.tsx` (`PlanReview`); `frontend/src/components/admin/device-plans/PlanActions.tsx` (`EndedPlan`); `frontend/src/api/devicePlans.ts` (`useDevicePlan`); `frontend/src/lib/devicePlans.ts` (`planInFlightSince`, `outcomeSummary`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPage.test.tsx` (`says each result with its reason, and a changed device loudly on the plan`, `a plan is read again each time it is opened`, `Look again reads the plan, which settles what was not known`, `Plan the rest again shows the new plan of the rows not created; none is offered when nothing is left`, `a confirm answered while the devices are still being written is read again until it is done`, `after a lost confirm the page keeps reading an open plan until the service has marked it`)
- **AI-PLAN-24.** Each refusal of the plan routes is shown where it was asked for, in the
  service's own words; the quota's 429 as AI-UI-2 words it. A `{code, message}` is a refusal
  whatever its status, a 502 included, since a plan route writes one only when it made no
  plan and wrote nothing. The browser takes the focus from the button of a request that is
  out; when the request was refused or its answer lost, the focus goes to where that is told,
  unless the person went on to another control. When the end of a lost request is known, the
  focus that was on its notice goes with it: a found plan is told in the same notice, and
  after a confirm the heading above the results takes it. \
  Enforced in: `frontend/src/components/admin/device-plans/PlanText.tsx` (`EndNotice`); `frontend/src/components/admin/device-plans/LostAnswers.tsx` (`LostPlans`, `LostConfirm`); `frontend/src/lib/devicePlans.ts` (`planFailureText`); `frontend/src/lib/removalOutcome.ts` (`REFUSES_WITH_A_CODE`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPage.test.tsx` (`%s is told in the service's words, and the page stays usable`, `the feature is switched off while the page is open: the confirm says so, and the next status takes the page away`, `the template was deleted: the form no longer holds it, and a confirm of a plan of it is refused`, `the session ended between the review and the confirm: one confirm, one refresh, and what is said is a refusal`); `frontend/src/test/pages/CreateWithAIPageTruth.test.tsx` (`is where the refused %s is told, each time`, `stays with a control the person went on to`); `frontend/src/test/pages/CreateWithAIPageLost.test.tsx` (`stays on the notice, which then says that a plan was made`, `is not taken from a control the person went on to`, `stays on the link of a plan that may be it when another shows beside it`, `goes to the heading above the results when a plan whose confirm was lost %s`, `is not taken from a control when the plan is done`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_refused_confirm_leaves_the_focus_where_it_is_told`)
- **AI-PLAN-25.** Any other failure, a 2xx that is no whole plan or, for a confirm, another
  plan included, is never called failed: the page says that the plan may have been made or
  may still be, or that the devices may have been created, and sends nothing again by itself.
  A plan is whole when it has as many rows as it counts, no value under a password field, and no
  part the page does not know (AI-PLAN-29). \
  The page then goes on reading until the end is known or the page is left, wherever in it the
  person goes: after a lost draft, refinement, or plan of the rest the list, while the list is
  on screen, until it is certain which plan was made; after a lost confirm the plan, while that
  is on screen, until the service has marked it and it is done, or says that there is no such
  plan (`plan_not_found`), which the page then says too. One such
  read runs at a time. A read that fails, one that is no whole answer or takes over 60
  seconds included, does not end it: the wait before the next one is as long as reads have
  been failing, from 4 to 30 seconds, and the page says so. Nothing is read behind a hidden
  tab. \
  No plan says which request made it. Just before it sends a request for a new plan the page
  reads the list, for ten seconds at most, and holds its buttons meanwhile. A plan may be the
  one of a lost request when it is the person's own, was made from the same plan or, for a
  draft, from none, and is not one the page had read or was answered before the request, or
  that another request of the page is known to have made; the page remembers those as long as
  it is there. Only one that is certain is said to have been made meanwhile: the one plan that
  may be it, which that read shows was not there, and which no other request that is out or
  lost may have made. Whether the read shows that goes by the service's clock alone: it held
  every plan there was, or one older than this. No plan is certain when, at the end of that
  read, a request for one from the same source that was sent before the page was left and
  opened again had been neither answered nor refused, however it ended since. Where none is
  certain the page says that the list holds a plan, or several, newest first, that may be it,
  picks none, and reads on. A plan is only ever a link, with its devices, template, and time.
  Once 15 minutes of reads have shown no plan that may be it the page says that none was
  probably made, and still reads. A plan the person made elsewhere from the same plan after
  that read, in another tab or before this page was reloaded, cannot be told from the lost one. \
  A failed read is said with its reason and Retry, never as an empty list or as waiting. An
  answer that arrives after the person left the screen it was asked on is told in a toast and
  moves nobody; a second draft waits for the first while the page is open. \
  Enforced in: `frontend/src/hooks/useLostAnswers.ts` (`useLostAnswers`); `frontend/src/hooks/usePlansRead.ts` (`usePlansRead`); `frontend/src/lib/lostPlans.ts` (`withFoundPlans`, `lostPlans`, `listReadBackTo`); `frontend/src/lib/statusPolling.ts` (`pollUntilKnown`); `frontend/src/lib/devicePlans.ts` (`isDevicePlan`, `isDevicePlanPage`, `planInFlightSince`, `PLAN_GONE_TEXT`, `NEW_PLAN_LOST_TEXT`, `CONFIRM_LOST_TEXT`); `frontend/src/hooks/useNewPlan.ts` (`useNewPlan`); `frontend/src/api/devicePlans.ts` (`useNewestPlans`, `readPlansBeforeARequest`, `useDevicePlan`); `frontend/src/components/admin/device-plans/LostAnswers.tsx` (`LostPlans`, `LostConfirm`, `ReadAgainNote`); `frontend/src/components/admin/device-plans/PlanView.tsx` (`PlanView`); `frontend/src/components/admin/device-plans/PlanList.tsx` (`PlanList`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPage.test.tsx` (`%s with %s is said to be not known, never to have failed, and is not sent again`, `a confirm answered with another plan is no answer`, `a confirm whose answer was lost shows what the service recorded`, `a draft whose answer was lost shows in the list when the service has made it, until the next draft`, `the list with %s is said not to be read, never to be empty, and Retry brings it`, `a plan with %s is said not to be read, offers nothing to confirm, and Retry brings it`, `%s %s after the person left the page is told in a toast and moves nobody`, `a draft that ends while another plan is on screen leaves that plan there, and holds a second draft until then`, `a plan with %s is said not to be read, and offers nothing to confirm`); `frontend/src/test/pages/CreateWithAIPageTruth.test.tsx` (`does not end the reading after a lost answer`, `when %s after it fail too`, `waits longer after each failed read, and at most 30 seconds`, `reads nothing behind a hidden tab, and goes on when it is shown again`, `when the sign-in ends and is %s`, `reads nothing once the page is left`, `a lost confirm is still followed after a look at the list`, `a confirm that is lost after the person went to the list is followed when the plan is opened again`, `a lost refinement is told on the plan it was asked from, and on no other`, `a failed read of a plan that nothing waits for is not said to be tried again`, `one read runs at a time when a refinement and then a confirm of one plan were lost`, `a draft that was answered is not taken for the lost one before it, which is still looked for`, `finds the plan while another page of the list is on screen`, `says after 15 minutes of reading that it was probably not made, and reads on`); `frontend/src/test/pages/CreateWithAIPageLost.test.tsx` (`a refinement from before the page was reloaded, and the lost one is still found`, `a refinement this page showed, left with the browser's Back more than five minutes before`, `an old draft of the list, which could not be read when the draft was sent`, `two lost drafts and one plan: neither is said to be probably not made, since the page cannot tell whose it is`, `is shown with its own time where the list could not be read before, opens as itself, and is still told of then`, `is told on the plan it was asked from too, where the page does not say that it reads`, `a request that was refused made no plan, so one after it is the lost one's`, `while it is, the button is held, a second click sends nothing, and nothing can be confirmed`, `a read that is not answered holds the request up for ten seconds, and then it is sent`, `is read no more, the page says that it is gone, and offers nothing to confirm`, `is read no more either when it is opened again and nothing of it is held`, `a 404 of the gateway is no word of the plan: it is still shown, and read on`, `by $way: the plan of the first $route is not said to be made for the second, whose answer was lost`, `a plan opened and left again is the same opening: the first one's plan is not taken for the second's`); `frontend/src/test/hooks/useLostAnswers.test.tsx` (`the page knows every plan it has read, in any page of the list or alone (AI-PLAN-25)`, `and keeps each when the cache has another read in its place, or none`, `$kind; read before: $before; list just before: $list; lost: $lost; then made: $holds`, `a plan that was there before the second request was sent is the first one's, and the next is the second's`, `while another request from the same plan is out, a new plan may be that one's, and its end decides`, `two plans that came at once, for one request, are both shown and neither is picked`, `a plan older than what the list showed then may have been on a later page of it`, `a browser whose clock is %s of the service's says the same`, `a request sent before the page was left and opened again may have made the plan, unless it had ended before the next was sent`, `after a $kind of $source that was out when the page was left, a lost $next is certain only when it was asked from another plan`, `nor is it certain when that request still waited for its own read of the list, or when the page was opened in between`, `one that was answered while the list was read for the next leaves no doubt`, `one that was lost leaves the doubt after its own plan was found too`, `a plan that the read before an earlier request held, and that is deleted since, is not a new one`, `a request lost now is looked for every few seconds, however long another has been`, `another person's plan, and one from another plan, is never it`); `frontend/src/test/lib/statusPolling.test.ts` (`a start that is not known counts as recent, and does not stop the reading`); `frontend/src/test/lib/devicePlans.test.ts` (`a plan whose %s is %s is not`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_draft_whose_answer_is_cut_shows_in_the_list_once_it_is_made`, `test_an_earlier_refinement_is_not_taken_for_one_whose_answer_was_cut`, `test_a_confirm_whose_answer_is_cut_shows_what_was_recorded`, `test_a_confirm_and_the_reads_after_it_are_lost_and_its_end_is_shown_all_the_same`)
- **AI-PLAN-26.** Beside the template of a draft the page links to the form of a new template
  (`?new=template`), which says that one plan makes one template and that dynamic and port templates
  are made in the template editor. The person can describe the device model there, and the
  assistant's proposal (AI-NEW-1) replaces the texts, the sections, and the fields in the form, each
  of which the person can change, add, or remove; without a provider the form is filled by hand. A
  proposal sets no default, no driver, and not "exclusive": the form has no place to take one from,
  and keeps the driver and "exclusive" as the person left them. Of the answers it sets the "yes" of
  AI-PLAN-27 alone. Each text of one line that is proposed stands without its line breaks and the
  spaces at its ends, and every one is sent without those spaces, but for a typed default of the
  kind text, which is sent as it was typed. What the service marks as not in the person's text is
  marked until the person changes it, key, label, and kind are called the assistant's words as long
  as they are, and its explanation and the lines the mask cut stand apart. The driver is picked by
  its name from those that are not of the type `Hypervisor`, and where stored templates of it have
  field keys this one lacks the page names them. The form and the description live in the state of
  the page alone. One proposal is asked for at a time and the form is held meanwhile; one that was
  refused or whose answer was lost says so and leaves the form as it was, one that comes while
  another screen is there is told in a toast, and one that comes after the page was left is gone,
  since HERD keeps none. What a plan of the form was refused for stands under that form and under no
  other: it goes with Start over, with a proposal, and with the form of another template. An answer
  that comes while another template's form is there is told in a toast, as on another screen. \
  Enforced in: `frontend/src/lib/templateDrafts.ts` (`formOfProposal`, `marksOf`, `isAssistants`, `keysOfDriver`, `isProposal`, `proposalFailureText`); `frontend/src/hooks/useTemplateDraft.ts` (`useTemplateDraft`); `frontend/src/pages/admin/CreateWithAIPage.tsx` (`DevicePlans`); `frontend/src/components/admin/device-plans/TemplateForm.tsx` (`DescribeModel`, `TemplateForm`, `DriverPicker`); `frontend/src/components/admin/device-plans/PlanBasis.tsx` (`StoredTemplate`); `frontend/src/api/devicePlans.ts` (`proposeTemplate`) \
  Pinned by: `frontend/src/test/lib/templateDrafts.test.ts` (`of 300 generated ones, whatever they propose: never a no, no default, no driver, and exclusive as it was`, `keeps the marks of a text for as long as the box holds it, and of a choice for as long as it is one`, `shows each text on the one line it is sent as`, `takes no default from the choices, however many were proposed`, `names each key once that a template of the driver has and this one lacks`); `frontend/src/test/pages/CreateWithAIPageTemplate.test.tsx` (`is found beside the template of a draft, and sends what the person corrected and answered`, `whatever is proposed (%i), a yes stands only where the kind or the name points to a secret, no default is filled, no driver picked, and nothing can be sent`, `is filled by hand without an AI provider, and keeps the focus where the person works`, `offers each driver of a device by its name, never a hypervisor's, and points at the fields its other templates have`, `a proposal that is %s is told where it was asked for, and the form stays as it was`, `one request is out at a time, the form is held meanwhile, and its answer is told where the person went`, `what a template was refused for is not told any more when the person %s`, `%s that comes while the form of another template is there is told in a toast, and leaves that form`, `says what one plan makes, and nothing of groups`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_template_is_proposed_corrected_and_created_with_its_devices`)
- **AI-PLAN-27.** Of every field but a yes or no the form asks whether it holds a password or
  another secret. "Yes" is set beforehand for a field of a proposal whose kind is a password or
  whose name points to a secret, by the service's `secret` (AI-NEW-5), which it computes from the
  kind, the key, and the label and takes from no model (AI-NEW-3). No answer is set for any other
  field, one that was typed by hand or filled from a plan among them, whatever its name, and "no"
  never. The page says beside such an answer that HERD set it, and why, and lists above the button
  each that the person has not touched; one press makes it a "no". A "no" stands when the field is
  renamed afterwards; where the new name points to a secret, the plan shows the service's `warning`
  beside it (AI-PLAN-29). A plan does not say who gave an answer. A proposed yes or no that becomes
  another kind is judged the same way then. The template cannot be sent while one field has no
  answer, a password field is answered "no", or a part is missing, and the page lists what is open.
  A field of the kind password, and one answered "yes", has no box for a default or for choices and
  none is sent, so choices proposed for a field that the page set to "yes" stay out of the request
  and are there again with a "no"; a default typed before the "yes" is forgotten. The page says that
  such a field gets no default, and that one that is not required stays empty in a plan. A number
  that the browser cannot keep as it is typed is no default. \
  Enforced in: `frontend/src/lib/templateDrafts.ts` (`templateRequest`, `whatIsOpen`, `fieldFaults`, `withAnswer`, `withKind`, `hasValueBoxes`, `defaultOf`); `frontend/src/components/admin/device-plans/TemplateFields.tsx` (`SecretQuestion`, `ValueBoxes`) \
  Pinned by: `frontend/src/test/lib/templateDrafts.test.ts` (`of 300 generated ones, no request is made while one field has no answer, and each answer is sent as it was given`, `a field of the kind %s answered %s`, `sets a yes by the kind and by the name, in both directions, whatever else the field holds`, `carries no choices and no default of a field it set to yes into the request, and a no brings the choices back`, `is the page's answer until the person gives one, and is listed as such`, `a yes or no that becomes another kind is asked about then, with a yes where its name points to one`, `a yes or no is sent without an answer, and is never asked for one`, `a default that was typed is forgotten when the field holds a secret, and does not come back with a no`, `a number's default typed as %j is %s`); `frontend/src/test/pages/CreateWithAIPageTemplate.test.tsx` (`whatever is proposed (%i), a yes stands only where the kind or the name points to a secret, no default is filled, no driver picked, and nothing can be sent`, `a yes takes the boxes for a default and for choices away, and what was typed there with them`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_template_is_proposed_corrected_and_created_with_its_devices`, `test_a_template_and_a_device_are_planned_and_created_by_keyboard_alone`)
- **AI-PLAN-28.** An open plan of a template alone can be confirmed, or its person adds devices: on
  a form of its own (`?on=<plan id>`), from a text or from a table, which is read and drafted for
  the plan and not for a stored template (AI-NEW-19). Each list makes another plan with the template
  and the devices. Another list is drafted on the plan of the template alone again, never on a plan
  that has devices, so the page reads no such draft as a refinement: the first list on a template is
  compared with nothing, and a refinement of it with that list (AI-PLAN-20). A plan that is
  confirmed, another person's, or creates no template gets no form. The columns of a table that was
  read for one template are forgotten when the form of another is shown; while a draft of that table
  is out, the other form shows them, held, and they are forgotten when it ends. Change the template
  goes back to the form: with its own answers while the page still has a form that holds what the
  plan was made of, also after another template or another proposal took its place, and else filled
  from the plan with every question open again. A proposal that is still out is dropped then. \
  Enforced in: `frontend/src/pages/admin/CreateWithAIPage.tsx` (`screenOf`, `DevicePlans`); `frontend/src/components/admin/device-plans/PlanForDevices.tsx` (`PlanForDevices`); `frontend/src/components/admin/device-plans/NewTemplate.tsx` (`TemplateSteps`); `frontend/src/api/devicePlans.ts` (`draftDevicesOnPlan`, `fetchEarlierPlans`); `frontend/src/lib/devicePlanTables.ts` (`draftedOn`, `templateOfPlan`); `frontend/src/lib/templateDrafts.ts` (`isFormOf`, `formOfPlan`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPageTemplate.test.tsx` (`are described on the plan of the template, and the new plan holds both`, `a refinement of them is compared with the first list, and other devices go on the template's own plan`, `are not drafted on a plan that %s`, `come from a table too, which is read for the plan, and whose columns can be changed there`, `goes back to the form with its own answers, while it still is that template`, `keeps the answers of two templates apart, and finds each form's own again`, `finds the answers of a template it planned after another proposal took the form`, `finds them after Start over too, and says nothing any more of what the assistant wrote of the form before`, `after a reload fills the form from the plan, and asks every question again`, `drops a proposal that was still out, which would replace the template gone back to`); `frontend/src/test/lib/templateDrafts.test.ts` (`the form is the plan's for as long as it says what the plan does, a secret of any kind included`, `of 300 generated plans the form holds every part, and every question is open again`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_template_is_proposed_corrected_and_created_with_its_devices`, `test_a_table_becomes_devices_on_a_new_template`)
- **AI-PLAN-29.** A plan that creates a template shows all of it above its devices, since it is
  written first: name, vendor, model, part number, description, the driver by its name, exclusive,
  and of every section each field with its label, key, kind, choices, default, whether it is
  required, and whether it holds a secret, with the service's `warning` beside it. Each stored text
  stands as AI-PLAN-20 says, and nothing is cut from 1024 pixels up. The page says that HERD does
  not check whether the driver finds its fields. `isWhole` is the one judge of whether a plan is
  shown, for a plan that is opened, answered, or read as an earlier one: it refuses a plan, a row, a
  field, a template, or a section with a part the page does not know, device groups among them; a
  template without `creates_template`, or the other way round; one of another name than the plan's;
  a password field of it with a default or with choices; no topology type beside devices or on a
  stored template; and a plan that is done and does not say what became of its template. Such a plan
  is in the list, and can be neither read nor confirmed on the page. Of a row's `marks` and `source`
  and of the plan's `source_table` it asks for the keys it needs and ignores any other; they say
  where a value came from and not what is created. The list names a plan by its template and its
  devices, so it does not say of one with device groups that it has them. \
  Enforced in: `frontend/src/components/admin/device-plans/NewTemplate.tsx` (`NewTemplate`); `frontend/src/components/admin/device-plans/PlanName.tsx` (`PlanName`); `frontend/src/lib/devicePlans.ts` (`isDevicePlan`, `isWhole`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPageTemplate.test.tsx` (`every part of a generated template is on screen as it is stored (%i)`, `stands above its devices, and the button counts and sends both`, `is in the list by what it creates, with a link to it`, `as the answer to a new template`, `as the answer to devices on a new template, from a text and from a table`, `as the plan another one was made from`); `frontend/src/test/lib/planOfTemplate.test.ts` (`%s is shown, and listed`, `so is each of 300 generated templates, alone and with devices`, `%s keeps the whole plan from being shown`); `frontend/src/test/pages/CreateWithAIPage.test.tsx` (`a plan with a device group, %s, is in the list, and opened it is neither shown nor confirmed`, `a plan that creates a device group is in the list, and opened it is neither shown nor confirmed`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_new_template_is_seen_whole_at_every_width`, `test_a_plan_with_a_device_group_is_listed_and_cannot_be_confirmed_here`)
- **AI-PLAN-30.** The button of such a plan counts both, `Create 1 template and <n> devices`, or
  `Create 1 template` where it has no device or every one is left out. What it says and the
  `writes` its press sends (AI-NEW-14) are one object, counted from the rows on screen and not read
  from the plan's own counts. A plan of devices alone sends no `writes`. Above the button the page
  says in which order HERD writes, that nothing is rolled back, and that each new device joins
  `No Pool` (INV-DEV-4), where administrators and people with access to that group see it until it
  is put in another group. The confirm may take 330 seconds, the service's own limits for both
  steps, and a sign-in that ends sooner is renewed first. \
  Enforced in: `frontend/src/lib/devicePlans.ts` (`writesOf`, `writesText`, `confirmBody`); `frontend/src/components/admin/device-plans/PlanActions.tsx` (`ConfirmBar`); `frontend/src/components/admin/device-plans/NewTemplate.tsx` (`WriteOrder`); `frontend/src/hooks/useConfirmPlan.ts` (`useConfirmPlan`); `frontend/src/api/devicePlans.ts` (`confirmDevicePlan`, `CONFIRM_WITH_TEMPLATE_MS`) \
  Pinned by: `frontend/src/test/lib/planOfTemplate.test.ts` (`a confirm that was given no counts sends none, and the service refuses it`); `frontend/src/test/pages/CreateWithAIPageTemplate.test.tsx` (`stands above its devices, and the button counts and sends both`, `without devices it can be confirmed alone, once for a double click`, `whose every device was left out still creates its template`, `a sign-in that %s is renewed first, once`, `a confirm refused for %s says so, and can be sent again`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_template_is_proposed_corrected_and_created_with_its_devices`)
- **AI-PLAN-31.** After the confirm the template says its result with the service's `reason` in
  full, then each device its own, and one line above sums up both. `Plan the rest again` is offered
  for devices that were refused or not tried, never for the template, and `Look again` also while
  the template is not known; where nothing is left the page offers nothing. While the plan is being
  written the page says that it is, reads it again by itself, also after a reload, and calls nothing
  failed; a toast tells a person who left what is being created. Once such a plan is done and its
  devices were sent, whatever became of them, the page reads it for 45 seconds more, by the
  service's `finished_at`, since the `problem` that says that the template changed meanwhile, or
  could not be checked, can come after the results (AI-NEW-22). \
  Enforced in: `frontend/src/components/admin/device-plans/NewTemplate.tsx` (`TemplateBadge`); `frontend/src/components/admin/device-plans/PlanActions.tsx` (`EndedPlan`); `frontend/src/lib/devicePlans.ts` (`endSummary`, `isLookedForAgain`, `planInFlightSince`, `templateReadSince`, `confirmLostText`, `beingCreatedText`); `frontend/src/hooks/useConfirmPlan.ts` (`useConfirmPlan`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPageTemplate.test.tsx` (`a template alone: %s, %s`, `with a device: %s (%s), %s (%s)`, `the plan's problem is said in full, above the results`, `the rest is planned on what the service answers, a stored template or the new one again`, `the rest that cannot be planned says why (%s)`, `reads the plan until it is done when %s, and never calls it failed`, `one %s that is answered while it is still written is told in a toast to a person who left`, `a page opened in the middle goes on reading, and shows a problem that is known a little later`); `frontend/src/test/lib/planOfTemplate.test.ts` (`reads a little longer after the last device, since the service looks at the template once more`, `a lost confirm and a plan that is gone name what may have been created`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_template_name_taken_after_the_review_creates_nothing`, `test_a_page_reloaded_during_a_confirm_shows_how_it_ended`)
- **AI-PLAN-32.** A password typed for a device on a new template is kept as AI-PLAN-22 says: of
  all the page sends, the confirm's request alone holds it, and it is gone when that was answered,
  and when the person leaves the review for another form. \
  Enforced in: `frontend/src/hooks/useConfirmPlan.ts` (`useConfirmPlan`); `frontend/src/components/admin/device-plans/PlanPasswords.tsx` (`PlanPasswords`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPageTemplate.test.tsx` (`is in the confirm's request and nowhere else, whatever the template (%i)`, `is forgotten when the person leaves the review by %s`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_template_is_proposed_corrected_and_created_with_its_devices`)

**Out of scope.** More than 50 devices from a text and a file of any kind (a table or a CSV
file of up to 500 devices is section 8.17), devices on a template
the same plan creates (section 8.21; a plan of a new template alone is section 8.20, and device groups for the devices of a plan are section 8.22), access, ports, cables,
a conversation, and changing or deleting a device (ADR 0020). The import itself is inventory's
(`inventory.md`, INV-BULK-31).

### 8.16 Database connections

**What it does.** A slow model, or a slow service beside this one, slows down the requests
that wait for it and no others.

**Surfaces.** Every function of `services/ai-orchestrator/app/` that has a database session.

**Rules.**

- **AI-POOL-1.** No pooled connection is held, and no transaction is open, while the service
  waits for the model or for another service, in any route and in the sweeper (issue #2557).
  A session holds its connection from its first statement until its transaction ends, a
  read's included, so what was read before a wait, the quota first of all, is ended with
  `end_read_transaction` right before it, in the function that waits. PostgreSQL shows no
  session of the service `idle in transaction` meanwhile. With the default pool (5 + 10)
  thirty slow turns at once leave a quota read and a generation's quota check at their usual
  speed. \
  The scan `tests/unit/test_ai_no_wait_in_a_transaction.py` reads every function of the
  service that has a session, follows its statements, and fails when anything it awaits
  without giving it the session may come while the transaction is open. A function counts as
  starting with one open, and one state stands for all the sessions of a function. Its
  docstring says what it takes for a session and what it does not see, among them: a
  session under a name it does not know, a function of another package that waits with the
  session it was given, a wait in a dependency that FastAPI resolves after another has
  read, a `yield`. `services/ai-orchestrator/tests/conftest.py` fails every test of the
  suite in which a request to another service, or AIClient's call to its provider, starts
  while a session begun in the same context is in a transaction. \
  Enforced in: `services/common/herd_common/read_transaction.py` (`end_read_transaction`); `services/ai-orchestrator/app/services/conversation_turn.py` (`open_later`); `services/ai-orchestrator/app/services/conversation_repo.py` (`expire_idle`); `services/ai-orchestrator/app/routes/reservation_assistant.py` (`_prepare_turn`, `_run_turn`); `services/ai-orchestrator/app/routes/generate.py` (`generate`); `services/ai-orchestrator/app/routes/template_identity.py` (`suggest_identity`); `services/ai-orchestrator/app/routes/purpose_classification.py` (`classify_purpose_preview`, `_run_classification`); `services/ai-orchestrator/app/services/purpose_signals.py` (`gather_internal_signals`); `services/ai-orchestrator/app/services/recipe_author.py` (`author_recipe`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`draft`, `refine`, `again`, `confirm`, `_write_devices`, `_write_template`, `settle`, `answer_of_the_model`, `rehearse_and_store`); `services/ai-orchestrator/app/services/device_plan_table_flow.py` (`draft_from_table`); `services/ai-orchestrator/app/services/device_plan_template_flow.py` (`plan_template`) \
  Pinned by: `services/ai-orchestrator/tests/test_no_connection_held_while_the_model_works.py` (`test_the_pools_one_connection_is_free_while_the_model_works`); `services/ai-orchestrator/tests/test_assistant_turn_hold_live_pg.py` (`test_no_session_is_in_a_transaction_while_a_turn_waits`, `test_no_session_is_in_a_transaction_while_the_first_question_waits_for_its_seed`, `test_a_transcript_read_that_loses_its_connection_costs_only_its_signal`); `tests/unit/test_ai_no_wait_in_a_transaction.py` (`test_no_function_of_the_service_waits_with_a_transaction_open`, `test_every_function_that_has_a_session_is_judged`, `test_the_scan_refuses_a_wait_that_may_be_in_a_transaction`, `test_the_scan_accepts_a_wait_after_the_transaction_has_ended`); `tests/integration/test_ai_assistant_tools.py` (`test_a_turn_that_waits_on_the_mock_holds_its_conversation_and_no_connection`)

### 8.17 A device plan from a table

**What it does.** An administrator pastes a table or sends a CSV file of up to 500 devices of
one existing template. The model, or the person, says which column is which field, and HERD
copies every value from the table itself. The rest is section 8.15: the rehearsal, the
review, the passwords, the one confirm (ADR 0020, issue #2608).

**Surfaces.** Routes `POST /admin/plans/table/columns` and `POST /admin/plans/table`
(`services/ai-orchestrator/app/routes/device_plan_tables.py`). The order of the steps is in
`services/ai-orchestrator/app/services/device_plan_table_flow.py`. The page
is Create with AI (section 8.15), which takes a table in place of a text (AI-TABLE-14 to
AI-TABLE-20); every other rule of that section holds for a plan from a table too.

**Rules.**

- **AI-TABLE-1.** Both routes are gated and sent as AI-PLAN-1 and AI-PLAN-2 say.
  `table/columns` reads the table and the template and answers the columns: it asks no
  model and stores nothing. `table` reads the same table again and makes the plan. It needs
  a configured provider (503), checks the daily quota (429), and books tokens (AI-PLAN-3)
  only when the request brings no `mapping`. Either way it has to name the `header_line`
  (AI-TABLE-13). Both take the template by `template_id`, or by `plan_id` the one an open plan
  creates (AI-NEW-19). \
  Enforced in: `services/ai-orchestrator/app/routes/device_plan_tables.py` (`read_table_columns`, `draft_plan_from_table`, `ai_client_maker`); `services/ai-orchestrator/app/services/device_plan_table_flow.py` (`read_columns`, `draft_from_table`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_both_routes_need_the_setting_and_an_admin`, `test_only_a_request_without_a_mapping_needs_a_provider_and_tokens`, `test_the_quota_is_checked_before_the_model_and_booked_after_it`, `test_the_columns_are_shown_as_the_assistant_would_get_them_and_nothing_else_happens`, `test_every_request_of_a_table_carries_the_callers_token_alone`); `tests/integration/test_admin_assistant_tables.py` (`test_a_user_reads_no_table`)
- **AI-TABLE-2.** No value of a plan made from a table comes from the model. Every name and
  value is the cell of its line and column without the spaces at its ends, or that cell read
  as AI-TABLE-9 says, or the one value the person gave a field for every row (AI-TABLE-8).
  Every line below the header that is not empty is one row of the plan. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_cells.py` (`table_rows`); `services/ai-orchestrator/app/services/device_plan_columns.py` (`read_mapping`, `MappingAnswer`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_tables.py` (`test_every_value_of_a_generated_table_is_its_cell_or_is_kept_beside_it`); `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_a_table_becomes_a_plan_and_the_plan_the_devices`, `test_no_answer_puts_a_value_into_a_plan_or_causes_a_write`, `test_a_model_that_obeys_the_table_still_only_maps`); `tests/integration/test_admin_assistant_tables.py` (`test_five_hundred_rows_are_stored_as_the_table_wrote_them`)
- **AI-TABLE-3.** The table is the `file` part of a multipart form, pasted text too. It holds
  at most 1 MiB (413 `body_too_large`), 500 rows (`too_many_rows`), and 60 columns
  (`too_many_columns`); a table past a limit is refused with the count found, never cut. It
  is read, judged, and copied on a bulk worker thread with no database connection held, and
  neither the file, its name, nor a column that is not mapped is stored or logged, but for the
  headers AI-TABLE-11 names. A part whose name the route does not have is 422 `part_unknown`,
  which names it: ignored, a misspelt `held_back` would leave its column open. A part sent
  twice, but for `held_back`, is 422 `part_repeated`: only the last would be read. Both are
  judged after the role and before the table is read. \
  Enforced in: `services/ai-orchestrator/app/routes/device_plan_tables.py` (`the_table`, `the_form`, `COLUMNS_PARTS`, `DRAFT_PARTS`); `services/ai-orchestrator/app/services/device_plan_table.py` (`read_table`, `TABLE_MAX_BYTES`, `MAX_TABLE_ROWS`, `MAX_TABLE_COLUMNS`); `services/ai-orchestrator/app/services/device_plan_table_flow.py` (`draft_from_table`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_tables.py` (`test_the_limits_are_counted_and_nothing_is_left_out`); `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_a_file_of_one_byte_more_than_the_limit_is_refused`, `test_a_part_sent_twice_is_refused_and_neither_is_read`, `test_a_part_of_another_name_is_refused_before_anything_else`, `test_the_parts_a_form_may_have_are_the_ones_its_route_reads`, `test_a_table_that_cannot_be_read_is_refused_by_both_routes_before_anything`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_no_connection_is_held_while_a_table_is_read_mapped_and_checked`)
- **AI-TABLE-4.** The table is UTF-8, a byte order mark dropped; anything else, and a NUL, is
  422 `table_not_text`. Quotation marks are read as in CSV. One that is not closed, text
  after a closing one, and white space before an opening one are 422 `table_not_read` with the
  line the row began on, never a shorter table. Without a named `separator` it is the one of
  comma, tab, and semicolon that gives every row that is not empty the same count of cells,
  at least two; where none or more than one does the answer is 422 `separator_unclear`, and a
  table that holds none of the three has one column. The headers are on the `header_line` the
  person names (AI-TABLE-13); 0 says that there are none, and a line no row begins on is
  422 `no_header_line`. A line ends at a line feed, a carriage return, or both, and at no other
  character, inside quotation marks too; a row is known by the line it begins on. A row of
  headers that a quotation mark carries over the next line is 422 `header_over_lines`, in both
  routes: a mark left open by mistake would take the devices under it into the headers. A header
  with a line break of its own is refused with it, since nothing tells the two apart. So the
  headers are text of the one line named, and no part of a row that began above it. An empty
  header reads "Column 4". Columns at the end with neither a header nor a cell do not count.
  Lines that are empty, lines above the header, and for each column the cells that lost spaces
  are counted in the answer. A header line that reads like a
  line of data is reported (`header_looks_like_device`), since the table may have none: a cell
  of it is an IP or MAC address or has one among its words, more than half of its cells that
  are not empty are addresses, numbers, dates, or a yes or no, or a cell of it stands again,
  letter for letter, in its column below. That is a warning for the person and holds nothing
  back (AI-TABLE-13). A table with no row is 422 `no_rows`. \
  Enforced in: `services/common/herd_common/csv_import.py` (`read_csv_table`); `services/ai-orchestrator/app/services/device_plan_table.py` (`read_table`, `_judge_header`, `_find_separator`, `_width`, `_stands_again`); `services/ai-orchestrator/app/services/device_plan_shapes.py` (`looks_like_data`) \
  Pinned by: `services/common/tests/test_csv_import.py` (`test_a_table_written_with_any_quoting_and_line_end_reads_back_as_it_was`, `test_a_quotation_mark_against_the_rules_names_the_line_the_row_began_on`, `test_a_space_before_the_mark_that_opens_a_cell_is_told_from_a_quoted_space`, `test_white_space_and_a_mark_inside_a_quoted_cell_are_its_own`, `test_both_readers_hold_the_one_lock_while_they_read`); `services/ai-orchestrator/tests/test_device_plan_tables.py` (`test_a_file_that_is_not_utf_8_text_is_refused`, `test_the_separator_that_fits_every_row_is_found`, `test_where_none_or_more_than_one_separator_fits_the_person_is_asked`, `test_a_title_above_the_header_is_counted_and_does_not_hide_the_separator`, `test_spaces_at_the_ends_are_removed_and_counted_for_each_column`, `test_a_first_line_that_reads_like_a_device_is_reported`, `test_headers_that_go_on_over_the_next_line_are_refused`, `test_a_line_end_at_either_end_of_a_header_is_not_lost_with_its_spaces`, `test_a_named_line_inside_a_quoted_cell_is_never_read_as_the_headers`, `test_a_line_end_in_a_cell_above_or_below_the_headers_refuses_nothing`); `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_a_table_with_no_header_says_so_and_loses_no_device`)
- **AI-TABLE-5.** A column is held back from the model, its header and the shapes of its cells,
  when its header is a credential's name by the key rule of `config_redaction`, holds a word of
  `CREDENTIAL_HEADER_WORDS` or one with an ending of `CREDENTIAL_WORD_ENDINGS` that is none of
  `HONEST_WORDS`, or is the key or the label of a password field of the template, or when the
  person marked it (`held_back`). A header is split into words at signs, spaces, digits, and
  changes of case, and a plural counts as its singular (`loginPw`, `pwd1`, `API Keys`); a
  password field's key and label are compared by their letters and digits alone, in any case. A
  header that merely begins with or holds the letters of such a word (`Pinout`, `Compass`) is
  not held back. No cell and no header of such a column is in a request to the model, a stored
  row, the plan's answer, a log line, or an import, unless the person mapped the column by
  hand, which they may not do with one they marked; `table/columns` names it by its header, so
  that the person can tell which one it is. That a cell stays from the model does not depend
  on this rule (AI-TABLE-6): the rule keeps the model from mapping such a column, and its
  header from the plan. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_columns.py` (`held_back_by_header`, `CREDENTIAL_HEADER_WORDS`, `CREDENTIAL_WORD_ENDINGS`, `HONEST_WORDS`, `shown_columns`); `services/common/herd_common/config_redaction.py` (`key_is_credential`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_tables.py` (`test_every_word_of_the_lists_holds_its_column_back_in_any_case_and_company`, `test_a_word_is_found_whatever_ends_it_and_begins_the_next`, `test_a_password_field_is_known_by_its_key_and_its_label_however_they_are_written`, `test_the_key_and_the_label_of_a_password_field_hold_a_column_back`, `test_an_honest_header_is_not_held_back`, `test_an_honest_word_that_ends_like_a_credential_is_open_and_covers_no_other`); `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_no_cell_and_no_header_of_a_held_back_column_goes_anywhere`, `test_no_model_is_asked_when_every_column_is_held_back`)
- **AI-TABLE-6.** No text of a line of data is in any request to the model. The model gets the
  template as AI-PLAN-5 says, without the fields given one value for every row, and for each
  column that is not held back its number, its header, and the shapes of its cells in the first
  5 rows that keep their cells (AI-TABLE-10): how many of them have each of the words below.
  The header line, which the request names (AI-TABLE-13), is the only text of the table in the
  question; each header goes through `redact_command_text` by itself and is cut to 80
  characters. `table/columns` answers the same headers and shapes, made by the same function,
  for the same table read the same way.

  The reason: which column a cell belongs to cannot always be told. An unquoted separator in
  a value, or a cell left out, moves a password under a neighbour of its column, and where the
  counts of cells agree nothing in the text says so. So no judgment of a cell or of its place
  has to be right for a password to stay from the model.

  A shape is the first of these that fits the cell, chosen from the set and never built from
  the cell. What each tells of a password that stands in a column not held back:

  | Shape | What has it | What it tells |
  |---|---|---|
  | `empty` | Nothing, or white space alone | That there is none |
  | `IPv4 address`, `IPv6 address` | An address, also with the length or mask of its network | That it is written as an address |
  | `MAC address` | Six pairs with `:` or `-`, or three groups of four with points | The same |
  | `whole number`, `number with a point` | ASCII digits, a minus sign, one point | That it is digits alone, as a PIN is, and not how many |
  | `yes or no` | A word inventory's import reads for `exclusive`, but `1` and `0`, which are numbers | That it is one of six words |
  | `date` | Year first or last, with `-`, `/`, or points, and a time or none | That it is written as a date |
  | `host name` | Three or more names of letters, digits, and hyphens with points between, the last of letters | That it is written so |
  | `one word` | Any other text without white space | That it has no white space |
  | `several words` | Any other text with white space inside | That it has some |

  There is no shape for letters, signs, or length, and none for "anything else": such a word
  would tell what a password is made of. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_shapes.py` (`CellShape`, `shape_of`, `shapes_of`); `services/ai-orchestrator/app/services/device_plan_columns.py` (`_shown`, `shown_columns`, `shown_text`, `mapping_message`, `build_mapping_tool`, `COLUMN_MAPPING_SYSTEM_PROMPT`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_shapes.py` (`test_the_set_is_closed_and_small`, `test_each_shape_and_what_does_not_have_it`, `test_the_answer_is_always_a_member_of_the_set_and_never_made_of_the_cell`, `test_the_question_is_built_from_the_header_line_and_the_closed_set_alone`, `test_two_tables_of_the_same_headers_and_shapes_are_the_same_question`, `test_a_column_has_no_place_for_a_cell`); `services/ai-orchestrator/tests/test_device_plan_tables.py` (`test_the_model_gets_the_shapes_of_the_first_five_rows_that_keep_their_cells`, `test_a_header_is_masked_too_and_the_mask_comes_before_the_cut`, `test_the_model_never_hears_of_a_column_held_back_or_of_a_password_field`); `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_no_cell_of_a_line_of_data_is_in_any_request_to_the_model`, `test_the_columns_are_shown_as_the_assistant_would_get_them_and_nothing_else_happens`)
- **AI-TABLE-7.** The one tool, `map_columns`, takes `name_column`, `fields` (pairs of a column
  and a field), and `explanation`. The answer is taken whole or not at all: a further key, a
  column or a field that was not offered (a password field among them), a field used twice, a
  second call, a key given twice in one object (section 13), or a stop reason AI-PLAN-6
  refuses is 502 `mapping_unreadable`; a cut reply is `answer_cut`; no name column is 422 `no_name_column`. One column may be the name and fill
  several fields, and one mapped to nothing is listed as not used. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_columns.py` (`read_mapping`, `_fault`); `services/ai-orchestrator/app/services/ai_client.py` (`map_columns`, `_one_whole_call`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_tables.py` (`test_an_answer_that_is_not_one_whole_mapping_is_refused`, `test_an_answer_may_use_a_column_twice_and_leave_others_out`, `test_an_honest_none_for_the_name_asks_the_person`); `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_no_answer_puts_a_value_into_a_plan_or_causes_a_write`); `tests/integration/test_admin_assistant_tables.py` (`test_an_answer_outside_the_rules_makes_no_plan`)
- **AI-TABLE-8.** With a `mapping` in the request no model is asked. It is held to the same
  rules, and 422 `mapping_not_usable` names the column and the field. An empty `mapping` part
  is refused the same way, never taken for none. `fill` gives a plain
  field that no column fills one text for every row, read as a cell is; an empty text gives
  nothing. Neither reaches a password field: HERD takes no password from a table. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_columns.py` (`requested_mapping`, `filled_values`, `_fault`); `services/ai-orchestrator/app/schemas/device_plan.py` (`FillRequest`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_tables.py` (`test_the_persons_mapping_is_refused_with_the_column_and_the_field`, `test_the_person_may_use_a_column_its_header_held_back`, `test_one_value_for_every_row_goes_to_a_plain_field_alone`); `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_a_mapping_that_cannot_be_used_makes_no_plan`, `test_an_empty_mapping_is_refused_and_not_taken_for_none`, `test_a_column_the_person_maps_by_hand_is_copied_and_the_model_never_hears_of_it`)
- **AI-TABLE-9.** For a number field, digits with an optional minus sign and an optional point
  and digits are read as a number; for a yes-or-no field, the words inventory's import reads
  for `exclusive`, in any case. Any other cell stays the text it is, and the rehearsal
  refuses its row. An empty cell is no value. The row's `source` holds its line number and,
  under `written`, the cell of each value that, written out, is not that cell letter for
  letter (`0022` read as 22), and of each whole number past 2 to the 53rd less one, which is
  stored exactly but which a browser rounds. A cell the credential mask would cut is copied, and its field is
  named in `looks_like_credential`. No value of these plans is marked `not_in_text`; the
  other marks of AI-PLAN-7 stay. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_cells.py` (`value_of`, `table_rows`); `services/ai-orchestrator/app/services/device_plan_shapes.py` (`TRUE_WORDS`, `FALSE_WORDS`, `NUMBER`); `services/ai-orchestrator/app/services/device_plan.py` (`EveryValueKnown`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_tables.py` (`test_a_cell_becomes_the_value_its_field_asks_for_or_stays_as_it_is`, `test_what_was_read_differently_is_kept_and_what_looks_like_a_credential_is_named`, `test_a_whole_number_a_browser_would_round_keeps_its_cell_beside_it`, `test_characters_that_do_not_show_are_marked_and_no_cell_is_called_a_stranger`); `tests/unit/test_import_boolean_words_parity.py` (`test_both_services_read_the_same_words`)
- **AI-TABLE-10.** A line with more cells than the header, empty ones at the end not counted,
  is a row HERD refuses itself: `refused` names the line and both counts, and the row holds no
  name and no value, since no cell is sure of its place. It is neither rehearsed nor sent. A
  line with fewer cells is kept, its last cells empty, and marked (`short_line`). One with
  more, those past the header's count empty, is kept and marked too (`extra_cells`): a
  separator inside a value may have moved the ones after it. A line is held against the
  count most lines have in the same way (the header's, where as many have that): where most
  lines have another count than the header, a line that has the header's is the odd one, with
  a cell left out or one too many, and is marked too. The header's count is its own
  whole one, its empty cells at the end counted, also where they are no column (AI-TABLE-4).
  So when the header and every line end in the same number of separators more, no line is
  marked. When only the lines do, every line is: an unquoted `Rack 1, Row 2` in every line
  above an empty last column gives the same counts. A row that runs over more than one line is
  kept as it is, since a value may hold a line break, and its `source` has beside `line` the
  line it ends on, `last_line`, otherwise the same number; `table/columns` lists the first line
  of each such row in `rows_over_lines`. Where a mark left open made the row, the devices on the
  lines after its first have no row, and their cells are part of its cells. The marks tell the
  person where to look. No cell stays from the model because of one. Without a header the count most lines have stands for the header's. When every line
  is too long the answer is 422 `no_row_to_check`, and no model is asked. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_table.py` (`_row`, `_count`, `_usual`); `services/common/herd_common/csv_import.py` (`read_csv_table`); `services/ai-orchestrator/app/schemas/device_plan.py` (`RowSource`, `columns_response`); `services/ai-orchestrator/app/services/device_plan_cells.py` (`table_rows`); `services/ai-orchestrator/app/services/device_plan_table_flow.py` (`draft_from_table`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`rehearse_and_store`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_tables.py` (`test_a_longer_row_loses_its_cells_and_a_shorter_one_is_marked`, `test_a_line_with_another_count_of_cells_is_marked`, `test_lines_that_all_end_in_one_separator_more_are_whole_only_where_the_header_does_too`, `test_one_defect_never_passes_for_a_whole_line_where_the_others_end_otherwise`, `test_where_as_many_lines_have_the_headers_count_the_header_decides`, `test_every_value_of_a_generated_table_is_its_cell_or_is_kept_beside_it`, `test_a_line_too_long_is_told_the_whole_count_of_the_header`, `test_without_a_header_the_count_most_lines_have_is_the_width`); `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_empty_cells_at_the_end_hide_no_line_whose_cells_may_have_moved`, `test_the_one_line_with_the_headers_count_is_marked_where_most_have_another`, `test_a_row_that_runs_over_several_lines_is_kept_and_marked_with_its_last_line`, `test_every_line_longer_than_the_header_leaves_nothing_to_check`, `test_a_row_inventory_refuses_and_one_it_would_not_read_as_a_number`); `tests/integration/test_admin_assistant_tables.py` (`test_a_row_over_two_lines_is_no_header_and_is_marked_as_a_device`)
- **AI-TABLE-11.** The plan keeps under `source_table` the separator, the header line, the
  counts of AI-TABLE-4, who made the mapping, the values given for every row, and each column
  with its number, its header, and its use. A column held back is kept by its number alone.
  The fingerprint covers `source_table` and each row's `source`. The answer of a plan from a
  text has neither key. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_cells.py` (`source_table`); `services/ai-orchestrator/app/services/device_plan.py` (`PlanContent`, `fingerprint`); `services/ai-orchestrator/app/schemas/device_plan.py` (`PlanResponse`, `PlanRowResponse`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_tables.py` (`test_the_fingerprint_covers_where_a_plan_came_from`); `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_another_mapping_of_one_table_is_another_plan`, `test_a_plan_whose_kept_source_was_altered_is_not_written`, `test_the_answer_of_a_plan_from_a_text_has_no_new_key`, `test_the_record_holds_the_mapping_before_the_write_is_sent`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_a_plan_of_500_rows_reads_back_exactly_as_it_was_shown`, `test_two_confirms_of_one_table_at_the_same_moment_send_one_import`)
- **AI-TABLE-12.** A plan made from a table, and every plan `again` makes from it, is not
  refined: 409 `made_from_a_table`. The model would write the rows. `again` carries
  `source_table` and each row's `source` over and leaves out the lines of AI-TABLE-10. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`refine`, `again`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_a_plan_from_a_table_is_not_refined_and_the_rest_of_it_is_planned_again`, `test_lines_with_too_many_cells_are_never_planned_again`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_the_rest_of_a_plan_is_made_again_beside_its_confirm`)
- **AI-TABLE-13.** Every draft of a table names its header line, whoever maps the columns:
  `header_line` is the number of the line that holds the headers, or 0 for a table without any.
  A draft without it is 422 `header_line_needed`, whatever else the request carries: only the
  caller's role and the form's own parts (AI-TABLE-3) are judged before it, no provider, quota,
  table, or inventory is read, and nothing is stored. So a header in a request to the model, and
  one the plan keeps (AI-TABLE-11), is a cell of the line the request names and holds no text of
  any other (AI-TABLE-4), and with 0 it is "Column 1", "Column 2", and so on. No judgment of what a line looks like has a
  part in this. \
  Without a `header_line`, `table/columns` answers the line HERD would take, the first that is
  not empty, with its number and its cells as the headers of the columns, for the person to say
  yes or to name another. That line is a guess on which nothing acts, and two warnings beside it
  say what speaks against it, whoever named the line: `header_looks_like_device` (AI-TABLE-4),
  and `lines_like_headers`, the lines below it, down to the last of the 5 rows of AI-TABLE-6,
  that may be the real headers under a title. Such a line does not read like a line of data and
  holds a credential's name (AI-TABLE-5; one word with two digits in a row, such as `auth-01`,
  is taken for the name of a thing) in a column whose own header is none; one with too many
  cells counts too, unless they are more than a table may have columns. A warning decides
  nothing. \
  Enforced in: `services/ai-orchestrator/app/routes/device_plan_tables.py` (`the_named_line`); `services/ai-orchestrator/app/services/device_plan_table_flow.py` (`draft_from_table`, `read_columns`); `services/ai-orchestrator/app/services/device_plan_table.py` (`read_table`, `header_line_needed`); `services/ai-orchestrator/app/services/device_plan_columns.py` (`lines_like_headers`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_table_routes.py` (`test_no_plan_is_made_of_a_table_whose_header_line_the_request_leaves_open`, `test_a_header_sent_or_kept_is_a_cell_of_the_line_the_person_named`, `test_no_quotation_mark_brings_another_line_into_the_headers`, `test_what_speaks_against_the_named_line_decides_nothing_of_the_plan`, `test_the_real_header_line_under_a_title_holds_the_passwords_back`, `test_the_model_gets_the_columns_as_they_were_shown_for_the_line_the_person_named`, `test_a_mark_on_a_column_holds_it_back_whatever_line_is_named`); `services/ai-orchestrator/tests/test_device_plan_tables.py` (`test_the_real_header_under_a_title_is_pointed_at_and_named_holds_the_passwords_back`, `test_a_real_header_longer_than_the_title_above_it_is_pointed_at`, `test_a_credentials_name_in_a_line_under_a_title_is_a_name_whatever_stands_beside_it`, `test_the_lines_that_may_be_the_real_headers_are_told_and_hold_nothing_back`, `test_a_line_that_reads_like_a_device_holds_no_column_back`); `tests/integration/test_admin_assistant_tables.py` (`test_no_plan_is_made_until_the_person_names_the_line_of_the_headers`)
- **AI-TABLE-14.** Create with AI takes a table in place of a text: pasted, or a file the person
  chooses, which is read into memory once and then stands in place of the pasted text, so both
  requests carry the same bytes. It is sent as the part `file` under the page's own name for
  it, never the file's. The service alone judges a table. The page stops one thing by itself:
  a file over `TABLE_BYTES_MAX`, the service's own limit, which it does not read. Drafting from a
  text is unchanged. \
  Enforced in: `frontend/src/components/admin/device-plans/TableForm.tsx` (`TableForm`); `frontend/src/hooks/useTableDraft.ts` (`useTableDraft`); `frontend/src/lib/devicePlanTables.ts` (`tableBytes`, `openFile`, `TABLE_BYTES_MAX`); `frontend/src/api/devicePlans.ts` (`readTableColumns`, `useDraftDevicePlanFromTable`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPageTable.test.tsx` (`sends what was pasted as a file part with the template alone, and asks nothing of the model`, `sends a chosen file in place of the text, without its name, and the text again once it is removed`, `stops only a file over the service's limit, in words, and sends one of exactly the limit`, `says that a file could not be read, and of two files chosen in a row takes the second`); `frontend/src/test/lib/devicePlanTables.test.ts` (`the page stops no file the service would read, and says the count of rows it takes`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_file_that_is_no_utf_8_text_is_refused_and_another_is_taken`)
- **AI-TABLE-15.** Before a draft the page shows all that `table/columns` answers: the separator, the
  rows, what was skipped, each warning with every line it names, and for each column its header,
  the spaces removed, and what the assistant would get of it: the header and the kinds of text
  in its first cells, or nothing and why. A column held back is named by its header here, so
  that the person knows which one it is; the plan has its number alone (AI-TABLE-11), but for
  one the person mapped by hand. The heading over the columns takes the focus when they come,
  unless the person has gone on to another control. The page says of a header line, a separator,
  or an encoding only what the service answered. \
  Enforced in: `frontend/src/components/admin/device-plans/ColumnsStep.tsx` (`ColumnsStep`); `frontend/src/lib/devicePlanTables.ts` (`tableFacts`, `HELD_BACK_LABELS`, `isColumnsAnswerTo`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPageTableShown.test.tsx` (`no key of either answer is without a place`, `none of these words is there when the service says nothing of the kind`, `a column held back (%s) says why, and no kind of text of it`, `a column the person holds back shows at once that nothing of it is sent`); `frontend/src/test/pages/CreateWithAIPageTable.test.tsx` (`columns that come leave the focus in the box the person types in`); `frontend/src/test/lib/devicePlanTables.test.ts` (`without %s is no answer`, `with a column without %s is no answer`)
- **AI-TABLE-16.** The line of the headers is the person's answer. The page shows the line HERD took,
  says that it is a guess, which it says of no line the person named, and holds Draft plan until
  the person says that it is the one, names another, or says that there is none; another is read
  first, so a draft always names the line and the separator of the columns on screen. Another
  table or separator forgets the columns, what was held back, the mapping, and the answer about
  the line; another template does too, but for what the person held back; another header line
  forgets the mapping. An answer that was asked for before such a change is dropped, as is an
  answer about another line or separator than the one asked for. What a draft was refused for is
  told beside the columns it was made from, and beside no others. One read and one draft are out
  at a time, and nothing a draft was made from can be changed while it is out. \
  Enforced in: `frontend/src/components/admin/device-plans/ColumnsStep.tsx` (`HeaderLine`); `frontend/src/hooks/useTableDraft.ts` (`useTableDraft`); `frontend/src/lib/devicePlanTables.ts` (`withTable`, `withTemplate`, `withColumns`, `draftRequest`, `isColumnsAnswerTo`); `frontend/src/pages/admin/CreateWithAIPage.tsx` (`DevicePlans`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPageTable.test.tsx` (`no draft can be sent on HERD's guess; named, its number is sent`, `%s is read before it counts, and the draft sends it`, `a line that is refused leaves the columns as they were and the question open`, `no answer about another line than the one asked for is taken`, `one on its way is dropped when %s changes, and nothing of it shows`, `the columns on screen go when %s changes, with the answer about the header line`, `a second press while one is out sends one request, of the columns and of the draft`, `while a draft is out nothing it was made from can change, and the other kind of draft cannot be sent`, `the tab hidden and shown again sends nothing and keeps what is there`, `a line the person named is never called a guess of HERD's`, `the refusal of a draft is gone when %s changes, also once the columns are read again`, `the refusal of a draft is gone with the mapping it was of, and does not come back with a start over`); `frontend/src/test/hooks/useTableDraft.test.tsx` (`an answer that came with the change of its table is dropped, and the next read counts (AI-TABLE-16)`); `frontend/src/test/lib/devicePlanTables.test.ts` (`another %s forgets the columns, the header line, the mapping, and the plans`, `another header line forgets the mapping and the plans and keeps what the person holds back`, `nothing until the person named the header line`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_table_without_headers_loses_no_device`)
- **AI-TABLE-17.** The assistant maps the columns, or the person does, which asks no model and is the
  only way while no provider is configured. A field that is no password field gets one column or
  one value typed for every device, never both. A column the person holds back cannot be picked;
  one that HERD holds back can, by hand alone (AI-TABLE-5), and the list of columns to pick from
  says which ones those are. The page names no password field as
  one to fill. \
  Enforced in: `frontend/src/components/admin/device-plans/FieldSources.tsx` (`FieldSources`); `frontend/src/lib/devicePlanTables.ts` (`plainFields`, `withHeldBack`, `draftRequest`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPageTable.test.tsx` (`a column held back is named in the draft, and is nothing the person can map`, `a mapping by hand sends the columns and the typed values, and needs no provider`, `with a provider the assistant is asked until the person says otherwise, and a typed value goes along`); `frontend/src/test/lib/devicePlanTables.test.ts` (`one source for a field: its column, and the typed value only where it has none`, `nothing for a field the template has no more, a password field, or a column the table has not`, `are all but the password fields, a field of no known type among those`)
- **AI-TABLE-18.** A plan from a table shows all its `source_table` and each row's `source` say: above
  the list how the table was read and where each column went, on each row its line or lines and
  what is odd about them (fewer or more cells than what the service compared with: the header or
  most lines, or most lines alone where there are no headers), and on each value the cell where it was read differently, and that it
  looks like a credential. A line with too many cells says that nothing was taken from it. Each
  kind of mark, and how the rows ended, is counted above the list, and the count is a filter;
  with one on, the page says how many devices the list shows and hides, above and below it, and
  the button still counts every row a confirm sends, with the number left out beside it. All
  rows are in the page, 500 too, so the browser's own search and a screen reader reach each. An
  answer whose rows do not say where they stood is not shown. Each refusal is told in the
  service's words; of `list_not_checked`, which has more than one cause, the page adds that
  no device was created, and that if the inventory did not answer another check of the same names
  can be the cause. \
  Enforced in: `frontend/src/components/admin/device-plans/PlanSource.tsx` (`PlanSource`, `RowSourceNotes`, `CellSourceNotes`); `frontend/src/components/admin/device-plans/RowFilter.tsx` (`RowFilter`, `HiddenRows`); `frontend/src/components/admin/device-plans/PlanRows.tsx` (`PlanRows`); `frontend/src/components/admin/device-plans/PlanActions.tsx` (`ConfirmBar`); `frontend/src/lib/devicePlanLooks.ts` (`rowLookLabels`, `rowLooks`); `frontend/src/lib/devicePlans.ts` (`isDevicePlan`, `isUnread`); `frontend/src/lib/devicePlanTables.ts` (`tableFailureText`, `NOT_CHECKED_ADVICE`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPageTableShown.test.tsx` (`no key of a row's source, of the table, or of its columns is without a place`, `%s, and without it the words are not there`, `finds the rows of each kind, and no other`, `every row shows at first; a filter shows its rows, says how many it hides, and holds nothing back from the confirm`, `says beside the button how many are left out while a password is still missing`, `after the confirm the filter is of the results, and one that is gone shows every row`, `a typed value that was read differently says that it was typed, not that it stood in the table`, `nothing of a table is said on a plan from a text, and Refine is there`, `a plan whose rows do not say where they stood, or whose table cannot be read, is not shown`, `a plan of 500 rows with ten fields that differ is drawn whole within its limit (AI-TABLE-18)`, `with the headers on line %i, a row with fewer or more cells is held against %s`, `speaks of no button, and of no value that all came from the table, where there is none`, `every value the service can give a mark, a reason, a separator, a use, or a result has its words, so one it gains later is missed here`); `frontend/src/test/pages/CreateWithAIPageTable.test.tsx` (`%s is told in the service's words on both, and the table stays`, `%s to the columns is said to be not known, and they are read again`, `%s to the draft is never called failed, is not sent again, and the table stays`, `a plan made behind a lost answer is found in the list`, `a list that was not checked names another check only for an inventory that did not answer, and no table a person may have left`, `a draft refused since its template is gone says so, although the columns are gone with it`); `tests/e2e/test_create_with_ai_playwright.py` (`test_five_hundred_rows_are_shown_filtered_and_found`, `test_a_plan_from_a_table_is_seen_whole_at_every_width`)
- **AI-TABLE-19.** In place of Refine such a plan offers Change the columns while the page holds its
  table as it was read for the plan. It goes back to the columns with the plan's own mapping, to
  be corrected by hand, and the next draft is another plan; the first stays open in the list.
  Otherwise the page says to give the table again. `Plan the rest again` is offered only when a
  row is left that the service would plan, and the new plan names the lines it leaves out
  (AI-TABLE-12). \
  Enforced in: `frontend/src/components/admin/device-plans/PlanSource.tsx` (`ChangeMapping`, `UnreadLines`); `frontend/src/lib/devicePlanTables.ts` (`withMappingOf`); `frontend/src/lib/devicePlans.ts` (`restOf`); `frontend/src/pages/admin/CreateWithAIPage.tsx` (`DevicePlans`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPageTable.test.tsx` (`goes back to the same table with the plan's mapping, by hand, and makes another plan without reading again`, `is not offered once the table is another, or after a reload`); `frontend/src/test/pages/CreateWithAIPageTableShown.test.tsx` (`is not offered when only lines with too many cells are left, which the service plans never again`, `names the lines it leaves out, and no row without a name as gone`); `frontend/src/test/lib/devicePlanTables.test.ts` (`is the plan's own, by hand, with what was held back and typed`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_file_becomes_devices_after_its_mapping_was_read_and_corrected`)
- **AI-TABLE-20.** The table, its columns, and the choices made on them live in the state of the page
  alone: not in the address, browser storage, the query or mutation cache, or a log, nor in a
  toast, but for a name that a refusal of the service repeats. They are gone when the person
  starts over, leaves the page, or confirms a plan the page knows to be of the table, which one
  found after a lost answer is not (#2623). That holds also when the confirm is answered after the
  person went back to the list; one whose answer was lost counts once the page shows the plan as
  written. A plan confirmed while another draft of the table is out leaves the table there for
  that draft. \
  Enforced in: `frontend/src/hooks/useTableDraft.ts` (`useTableDraft`); `frontend/src/api/devicePlans.ts` (`readTableColumns`); `frontend/src/components/admin/device-plans/PlanReview.tsx` (`PlanReview`); `frontend/src/hooks/useConfirmPlan.ts` (`useConfirmPlan`) \
  Pinned by: `frontend/src/test/pages/CreateWithAIPageTable.test.tsx` (`is nowhere but on screen while it is there, and nowhere at all once it is started over or left`, `left and opened again, the page holds nothing of it`, `is forgotten when a plan of it was confirmed`, `is gone once a plan of it was written, also when the person went back to the list before the answer`, `the whole of both requests: the table, the choices, and nothing else of the page`, `stays while another draft of it is out, whose refusal is then told on the form`, `stays for the plan another draft of it makes, also when the person waited on the written one`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_file_becomes_devices_after_its_mapping_was_read_and_corrected`)

**Out of scope.** Excel files, a table fetched from an address, rows of more than one
template or topology type, columns split or joined into a value, changing a device that
exists, and any change to inventory's import or its dialog.

### 8.18 A proposed template

**What it does.** An administrator describes a device model, and the assistant proposes the
structure of a template for it: what it is called, its sections, and its fields. The person
corrects it. The model decides nothing about a template, and a proposal is no plan: nothing is
stored, and inventory is asked nothing (ADR 0020, issue #2622).

**Surfaces.** Route `POST /admin/plans/template/proposal`
(`services/ai-orchestrator/app/routes/device_plan_templates.py`). The page Create with AI puts the answer in a
form (AI-PLAN-26). A plan is made only from the whole template a person sends (8.20).

**Rules.**

- **AI-NEW-1.** The route is gated as AI-PLAN-1 and AI-PLAN-2 say and needs a configured
  provider (503). It writes the caller's daily tokens and no other row, and sends no request
  to inventory or to any other service, whatever the model answered: a proposal exists only in
  the answer. \
  Enforced in: `services/ai-orchestrator/app/routes/device_plan_templates.py` (`propose_template`); `services/ai-orchestrator/app/services/device_plan_proposal.py` (`propose`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_proposal_routes.py` (`test_the_setting_the_role_and_the_provider_are_asked_for_before_the_model`, `test_a_proposal_is_answered_with_its_help_and_nothing_is_kept`, `test_a_model_that_obeys_the_text_yields_a_proposal_and_nothing_else`); `services/ai-orchestrator/tests/test_device_plan_proposal_live_pg.py` (`test_many_proposals_at_once_leave_the_pool_to_others`); `tests/integration/test_admin_assistant_templates.py` (`test_a_user_gets_no_proposal`, `test_a_description_becomes_a_structure_to_correct_and_nothing_is_stored`)
- **AI-NEW-2.** The model gets the person's text, 1 to 20000 characters, after the mask of
  AI-PLAN-5 and framed as data, the fixed rules, and the one tool. No template, driver, group,
  or person is named in the request. The answer's `masked_lines` names the lines the mask cut. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_proposal.py` (`propose`, `proposal_message`, `PROPOSE_TEMPLATE_TOOL`, `TEMPLATE_PROPOSAL_SYSTEM_PROMPT`); `services/ai-orchestrator/app/schemas/device_plan_proposal.py` (`TemplateProposalRequest`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_proposal_routes.py` (`test_the_model_gets_the_masked_text_and_nothing_else`, `test_a_text_outside_its_bounds_is_refused_and_not_quoted`); `services/ai-orchestrator/tests/test_device_plan_proposal.py` (`test_the_model_is_told_the_limits_and_that_the_text_is_data`)
- **AI-NEW-3.** The one tool, `propose_template`, takes `name`, `vendor`, `model`,
  `part_number`, and `description`, each a text or null; `sections`, each a `name` and
  `fields`; of a field the `key`, `label`, `type`, `required`, and `options`; and an
  `explanation`. There is no place for a driver, a default, a group, or the statement that a
  field is no secret. An answer is taken whole or not at all: any other key at any depth, one
  that differs by its case, a blank, or a look-alike letter among them, a value of another
  type, a missing `sections`, section `name` or `fields`, field `key`, `label`, or `type`, a
  text no answer can carry (a lone surrogate), a second call, a key given twice in one object
  (seen only with an OpenAI-compatible provider, section 13), or a stop reason AI-PLAN-6
  refuses is 502 `proposal_unreadable`; a cut reply is `answer_cut`; no call at all is
  `assistant_failed`. More than 10 sections or 60 fields in all is 422 `too_many_fields`,
  never a shorter template. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_proposal.py` (`TemplateAnswer`, `SectionAnswer`, `FieldAnswer`, `read_proposal`, `MAX_SECTIONS`, `MAX_FIELDS`); `services/ai-orchestrator/app/services/ai_client.py` (`propose_template`, `_one_whole_call`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_proposal.py` (`test_an_answer_with_one_fault_anywhere_is_refused_whole`, `test_a_text_no_answer_can_carry_refuses_the_proposal`, `test_more_than_fits_is_refused_and_never_a_shorter_template`, `test_the_tool_offers_what_is_read_and_has_no_place_for_a_decision`); `services/ai-orchestrator/tests/test_device_plan_proposal_routes.py` (`test_an_answer_with_one_fault_anywhere_is_refused_and_quoted_nowhere`, `test_a_template_that_is_too_large_is_refused_whole`, `test_each_broken_reply_is_one_refusal_with_its_tokens_booked`, `test_only_a_reply_that_ended_by_itself_is_a_whole_proposal`); `tests/integration/test_admin_assistant_templates.py` (`test_an_answer_that_is_more_than_a_structure_is_refused`)
- **AI-NEW-4.** An answer with the right shape is answered as it was given, markup and odd
  characters as text; only the explanation loses the spaces at its ends and is cut at 4000
  characters. Whether a template may have such a key, name, or choice is inventory's to say
  (INV-TPL-5, INV-TPL-7, INV-TPL-32), so a proposal can hold what inventory would refuse. Every
  structure inventory's schema takes in these parts is answered, `required` as a boolean. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_proposal.py` (`read_proposal`); `services/ai-orchestrator/app/services/device_plan_template.py` (`FieldKind`); `services/ai-orchestrator/app/schemas/device_plan_proposal.py` (`proposal_response`) \
  Pinned by: `tests/unit/test_template_proposal_parity.py` (`test_every_structure_inventory_takes_is_answered_as_it_was_given`, `test_the_parts_and_kinds_of_a_proposal_are_inventorys_own`); `services/ai-orchestrator/tests/test_device_plan_proposal.py` (`test_every_honest_structure_is_answered_as_it_was_given`); `services/ai-orchestrator/tests/test_device_plan_proposal_routes.py` (`test_every_honest_answer_comes_back_as_it_was_given`)
- **AI-NEW-5.** HERD adds two helps, and nothing rests on either. A field's `secret` is true
  where the model chose the type `password`, or where the key or the label is a credential's
  name by the rule of AI-TABLE-5; otherwise it is null, the question open for the person, and
  there is no "no". It is there for a boolean too, whose type the person can still change. The
  name, vendor, model, part number, and each choice carry the marks of AI-PLAN-7, judged by
  the person's own text. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_proposal.py` (`secret_beforehand`, `TemplateProposal`); `services/ai-orchestrator/app/services/device_plan_template.py` (`named_like_a_secret`); `services/ai-orchestrator/app/services/device_plan_columns.py` (`held_back_by_header`); `services/ai-orchestrator/app/schemas/device_plan_proposal.py` (`ProposedField`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_proposal.py` (`test_a_secret_is_only_ever_answered_yes_beforehand`, `test_what_is_not_in_the_persons_text_is_marked_on_four_parts_and_each_choice`); `services/ai-orchestrator/tests/test_device_plan_proposal_routes.py` (`test_a_proposal_is_answered_with_its_help_and_nothing_is_kept`)
- **AI-NEW-6.** A proposal is billable: the quota is checked before the model (429) and the
  tokens are booked as soon as it has answered, for every refusal of AI-NEW-3 too
  (AI-QUOTA-5). A request the page gives up runs to its end and is booked. Two at once with
  room for one are both answered and both booked (AI-QUOTA-2). No connection is held while the
  model works (AI-POOL-1). \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_proposal.py` (`propose`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`answer_of_the_model`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_proposal_routes.py` (`test_the_quota_is_asked_before_the_model_and_booked_after_it`, `test_each_broken_reply_is_one_refusal_with_its_tokens_booked`, `test_a_booking_that_fails_does_not_take_the_proposal_away`); `services/ai-orchestrator/tests/test_device_plan_proposal_live_pg.py` (`test_no_connection_is_held_while_the_model_works`, `test_two_proposals_with_room_for_one`, `test_proposals_at_the_same_moment_book_each_answer_once`, `test_a_page_that_goes_away_still_pays_for_what_the_model_wrote`)

**Out of scope.** The driver and defaults, which are the person's to give (8.20), device groups,
dynamic and port templates, and changing a stored template (issue #2622).

### 8.19 The steps of a confirm

**What it does.** HERD can always say of each request of a confirmed plan whether it was sent
and how it ended, also when the confirm stopped halfway (ADR 0020, ADM-5 and ADM-6, issue
#2622). A plan has one step, its devices or the template it creates (8.20), or both, one after the
other (8.21), and after the devices two for each device group it creates (8.22). The record and its
two writes, the mark and the close, take any number of steps.

**Surfaces.** No route and no answer of its own. `device_plans.steps` holds the record
(`services/ai-orchestrator/app/services/device_plan_steps.py`); `services/ai-orchestrator/app/services/device_plan_store.py` is the one place that writes it.

**Rules.**

- **AI-NEW-7.** A confirm marks each step before it sends the step's request: one UPDATE,
  committed, that asks that the plan is still `open` for the first step and still
  `confirmed` for each later one. It reads the record under the plan's row lock and keeps
  the lock to its commit, so a mark or an end that is stored at the same moment is not
  lost. When a request arrives at inventory, the stored plan therefore names the person and
  that step. The record holds of each marked step when it was sent, until when the confirm
  may be busy with it, and then how its request ended (`done`, `refused`, `not_sent`, or
  `not_known`, AI-COMMIT-23), with the reason, the ids it learned, and the ends of rows
  that are kept nowhere else. A step that is not in the record was not sent; only a plan
  that a HERD without this record confirmed has no record of the import it sent. A step is
  marked once; one that could not be marked is not sent. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_store.py` (`mark_confirmed`, `mark_step`, `_mark`, `store_results`); `services/ai-orchestrator/app/services/device_plan_steps.py` (`Step`, `ended`); `services/ai-orchestrator/app/services/device_plan_results.py` (`StepEnd`, `results_of_import`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`confirm`, `_write_devices`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_steps.py` (`test_the_step_is_on_record_when_its_request_arrives_and_its_end_after`, `test_the_record_says_how_the_request_ended`, `test_the_record_carries_a_template_the_devices_a_group_and_its_members`, `test_no_step_is_marked_twice_out_of_turn_or_for_somebody_else`, `test_a_step_reads_back_as_it_was_stored`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_the_committed_record_names_the_person_and_the_step_when_a_request_arrives`, `test_what_is_recorded_while_a_mark_waits_for_the_row_is_kept`, `test_two_confirms_at_the_same_moment_send_one_import`)
- **AI-NEW-8.** A plan whose confirm stopped is closed by the first read of it, the list's
  too, after the time of every step that was marked. The close makes the plan `done` under
  its row lock: a marked step with no answer is `not_known` and so are its rows, and the
  rows of an import that was never marked are `not_tried`. The mark and the close exclude
  each other, in both orders and at the same moment, so after a close no step is marked any
  more, and `not_tried` is a fact and not a guess. Every later read says the same, but for
  a row that is settled since (AI-PLAN-14). What the confirm still learns, an answer or
  that it sent nothing, is added to what the close wrote. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_store.py` (`close_if_stopped`, `page`, `results_now`); `services/ai-orchestrator/app/services/device_plan_steps.py` (`closed`); `services/ai-orchestrator/app/services/device_plan_results.py` (`results_of_stopped`, `merged_end`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`settle`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_steps.py` (`test_a_confirm_that_stopped_is_closed_by_the_first_read_after_its_time`, `test_a_plan_closed_between_two_steps_says_what_was_never_sent`, `test_a_cancelled_confirm_is_closed_like_one_that_stopped`, `test_an_answer_that_comes_after_the_plan_was_closed_is_added`, `test_a_first_read_that_learns_nothing_still_says_when_the_plan_was_done`, `test_a_plan_is_closed_at_the_end_of_its_last_steps_time_and_not_before`, `test_two_writers_of_one_steps_end`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_of_a_mark_and_a_close_the_one_that_holds_the_row_wins`, `test_a_mark_and_a_close_at_the_same_moment_exclude_each_other`, `test_a_reader_of_a_plan_that_is_being_written_waits_for_nobody`, `test_readers_of_a_stopped_plan_at_the_same_moment_say_the_same`)
- **AI-NEW-9.** No reader closes a plan whose confirm can still send. The time of a step is its
  request's own limit and, where another step follows, what the confirm does before it marks
  that one; for the devices, where their step is the last, the import's 120 seconds
  (with groups AI-NEW-31), and for a template those and the 30 of reading it back (AI-NEW-17).
  Readers judge it by the database's clock, from the time of the mark. The confirm counts it on
  its own clock from before the mark, ends the import by then, and sends none after: a confirm
  that was held up that long between the mark and the import sends nothing and says so, and its
  rows are `not_tried`, also where a reader closed the plan meanwhile with its rows
  `not_known`. A later step gives the plan time again. A plan confirmed before steps were
  recorded has the import's 120 seconds from its confirm. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_store.py` (`_mark`, `_runs_until`, `close_if_stopped`); `services/ai-orchestrator/app/services/device_plan_inventory.py` (`send_import`, `_send_file`); `services/ai-orchestrator/app/services/device_plan_results.py` (`HeldUp`, `results_of_import`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_steps.py` (`test_a_confirm_that_stopped_is_closed_by_the_first_read_after_its_time`, `test_a_later_step_gives_the_plan_time_again`, `test_a_plan_is_closed_at_the_end_of_its_last_steps_time_and_not_before`, `test_a_plan_is_not_closed_while_any_marked_step_may_still_be_sent`, `test_a_confirm_that_wakes_up_after_its_time_sends_nothing`, `test_an_import_is_sent_only_before_its_deadline`, `test_an_import_that_left_is_never_called_held_up`, `test_an_import_ends_by_its_deadline_or_its_own_limit`, `test_the_time_is_judged_by_the_databases_clock`, `test_the_time_of_a_step_is_over_for_the_confirm_before_it_is_for_a_reader`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_plans_confirmed_before_steps_were_recorded_read_as_they_did`)

**Out of scope.** Going on with a plan that stopped: the passwords live as long as the confirm
request (AI-PLAN-12), so what was not tried is planned again (AI-PLAN-15).

### 8.20 A plan that creates a template

**What it does.** An administrator sends a whole new device template, with an answer for each
field whether it holds a password or another secret. HERD rehearses it against inventory, the
person reads the plan and confirms it, and only then is the template created, with the person's
own rights, and read back (ADR 0020, issue #2622). No model is asked, and nothing of a proposal
(8.18) reaches a plan but through the body the person sends. Devices on that template are added in
further plans (8.21); this section holds for those too, where it does not say otherwise.

**Surfaces.** Route `POST /admin/plans/template`
(`services/ai-orchestrator/app/routes/device_plan_templates.py`), and the routes of 8.15 for the
plan it makes. What is planned is in `services/ai-orchestrator/app/services/device_plan_template.py`, what became of it in
`services/ai-orchestrator/app/services/device_plan_template_ends.py`, and the order of the steps in
`services/ai-orchestrator/app/services/device_plan_template_flow.py` and `services/ai-orchestrator/app/services/device_plan_flow.py`. The page Create with AI
makes, shows, and confirms such a plan (AI-PLAN-26 to AI-PLAN-32).

**Rules.**

- **AI-NEW-10.** `POST /admin/plans/template` is gated as AI-PLAN-1 and AI-PLAN-2 say. It needs
  no provider, asks no model, and books no tokens. It takes `name`, `vendor`, `model`,
  `driver_id`, and `sections`, and may take `part_number`, `description`, `exclusive` (true when
  left out), and `template_type`, which can only be `device`: a dynamic or a port template is 422
  with a sentence of its own. A key the request does not have, an icon or a poll interval among
  them, is 422 and never left out without a word. The values are read as inventory's own schema
  reads them, an empty description or part number as none. Every template that schema takes, with
  these parts, makes a plan, unless a secret comes with a default or with choices or the answers
  of one key differ (AI-NEW-11), the driver cannot be used (AI-NEW-12), or the name is taken or
  differs from a stored one only by spaces at its start or end (INV-BULK-31). \
  Enforced in: `services/ai-orchestrator/app/routes/device_plan_templates.py` (`plan_new_template`); `services/ai-orchestrator/app/services/device_plan_template.py` (`TemplatePlanRequest`, `GivenSection`, `GivenField`, `planned_template`) \
  Pinned by: `tests/unit/test_planned_template_parity.py` (`test_every_template_inventory_takes_makes_a_plan_and_is_created_as_it_was_sent`, `test_both_services_name_the_parts_the_kinds_and_the_refusals_alike`); `services/ai-orchestrator/tests/test_device_plan_template.py` (`test_another_type_of_template_is_refused_for_its_type`, `test_a_part_that_would_be_left_out_is_refused`); `services/ai-orchestrator/tests/test_device_plan_template_routes.py` (`test_what_is_planned_rehearsed_and_written_is_what_the_person_sent`, `test_a_dynamic_or_a_port_template_is_refused_in_its_own_sentence`); `tests/integration/test_admin_assistant_templates.py` (`test_a_user_plans_no_template`)
- **AI-NEW-11.** Of every field but a boolean the person says whether it holds a password or
  another secret: `secret`, true or false. One left out or null is 422 `field_not_answered`, which
  names the fields; no answer is filled in for anybody. True stores the field as type `password`,
  whatever its type was, also for a boolean, and a default or choices sent with it are 422
  `password_field_has_a_value`, naming the field and never the value. A field of type `password`
  answered false, and a key that is a secret in one section and not in another, are 422
  `field_answers_differ`, since inventory hides a key's values by any of its definitions. What is
  planned has no place for a password default: the type of a planned password field holds null for
  the default and for the choices, and the plan, its answer, and the row inventory gets are made
  of that type alone. The answer carries a `warning` beside a field that was answered false
  although its key or label is a credential's name by the rule of AI-TABLE-5. HERD cannot know
  whether the person answered rightly (section 13). \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_template.py` (`planned_sections`, `PasswordField`, `PlainField`, `PlannedTemplate`, `named_like_a_secret`); `services/ai-orchestrator/app/schemas/device_plan_template.py` (`NewTemplateField`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_template.py` (`test_a_field_is_planned_only_with_the_persons_answer`, `test_only_true_and_false_are_answers`, `test_the_open_fields_are_named_wherever_they_stand`, `test_a_secret_with_a_default_or_with_choices_is_refused_and_not_quoted`, `test_a_key_that_is_a_secret_in_one_section_is_one_in_every_section`, `test_a_plan_has_no_place_for_a_password_default`); `services/ai-orchestrator/tests/test_device_plan_template_routes.py` (`test_a_template_without_an_honest_answer_goes_nowhere`, `test_a_plain_field_named_like_a_credential_is_planned_with_a_warning`)
- **AI-NEW-12.** The person names the driver by its id. HERD reads it with the person's token and
  keeps id and name in the plan: 404 `driver_not_found` when there is none, 422
  `driver_not_usable` for one of the type `Hypervisor`, and the refusals of a template that cannot
  be read (AI-PLAN-11) for one that cannot. The confirm reads it again before the mark, and a
  driver that is gone, has another name, or is of the type `Hypervisor` by then is 409
  `driver_changed`: the import finds the driver by its name, and inventory would refuse the last,
  which would use the plan up. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_template_flow.py` (`_driver`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`refuse_if_changed`); `services/ai-orchestrator/app/services/device_plan_inventory.py` (`read_driver`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_template_routes.py` (`test_a_driver_that_cannot_be_used_or_read_makes_no_plan`, `test_the_driver_is_read_again_before_the_write`); `tests/unit/test_planned_template_parity.py` (`test_both_services_name_the_parts_the_kinds_and_the_refusals_alike`)
- **AI-NEW-13.** The template is rehearsed before the plan is stored, by inventory's rehearsal of
  templates and devices together (INV-BULK-32), with no devices, in the row the confirm will send.
  Only `create` makes a plan. `reject` is 422 `template_refused` with inventory's reason, a taken
  name among them, so no plan holds a template inventory refused. A rejection that is a failure of
  inventory's database, an answer that does not report exactly this template, no answer, and a
  refusal of the whole request are 502 `list_not_checked`; `update` or `skip` is 502
  `create_only_not_honored`. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_template_flow.py` (`plan_template`); `services/ai-orchestrator/app/services/device_plan_rehearsal.py` (`rehearse_template`, `_refuse_unless_created`, `_rehearsed`, `_not_checked`); `services/ai-orchestrator/app/services/device_plan_results.py` (`read_report`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_template_routes.py` (`test_only_a_template_the_rehearsal_would_create_makes_a_plan`); `tests/unit/test_planned_template_parity.py` (`test_the_rehearsal_and_the_import_say_the_same_of_every_planned_template`); `tests/integration/test_admin_assistant_templates.py` (`test_inventory_says_what_a_template_may_not_hold`, `test_a_template_name_taken_after_the_review_keeps_its_template`)
- **AI-NEW-14.** A confirm names what it creates: `writes`, with the counts `template`, `devices`
  (the rows a confirm sends), and `groups`. For a plan that creates more than devices a missing
  `writes`, or one with other counts, is 409 `not_all_shown`, in every state of the plan, and
  nothing is written. A plan of devices alone needs none, and a wrong one refuses it too. The
  answer of such a plan carries `creates_template: true`, in the list as well, and `new_template`;
  every other plan's answer has neither key. Create with AI shows the template and sends the counts
  it showed (AI-PLAN-29, AI-PLAN-30). \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`writes_of`, `_refuse_unless_all_was_shown`); `services/ai-orchestrator/app/schemas/device_plan.py` (`PlanWrites`, `PlanSummary`); `frontend/src/lib/devicePlans.ts` (`isDevicePlan`, `isWhole`, `writesOf`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_template_routes.py` (`test_a_confirm_that_does_not_name_the_template_writes_nothing`, `test_counts_that_are_no_counts_are_refused`, `test_a_plan_of_devices_alone_needs_no_counts`); `frontend/src/test/lib/devicePlans.test.ts` (`a plan that says only in part that it creates a template is none the page can show, %s, and the list still reads it`); `frontend/src/test/pages/CreateWithAIPageTemplate.test.tsx` (`stands above its devices, and the button counts and sends both`); `tests/e2e/test_create_with_ai_playwright.py` (`test_a_plan_with_a_device_group_is_listed_and_cannot_be_confirmed_here`)
- **AI-NEW-15.** The confirm marks the step `template` (AI-NEW-7), sends one import of one row
  with `create_only=true`, whose body is the stored plan's template with the driver by its name,
  stores how it ended, and reads the template back: the one of exactly that name in
  `GET /templates`. Something may be made on the template only when it is the person's, was created
  not before the mark, nobody has changed it since, and its name, type, driver, vendor, model,
  part number, description, exclusive flag, and sections are equal to the plan's. Values are
  compared and not text; the plan holds the full form inventory stores, each key of a field given
  and a number as a decimal, so a template nobody touched is always equal. A change between this
  read and a later write is not seen (ADR 0020). \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`confirm`, `_write_template`, `_look_for_template`); `services/ai-orchestrator/app/services/device_plan_inventory.py` (`send_template_import`, `find_template`); `services/ai-orchestrator/app/services/device_plan_template.py` (`import_row`, `is_as_planned`); `services/ai-orchestrator/app/services/device_plan_template_ends.py` (`why_no_device`) \
  Pinned by: `tests/unit/test_planned_template_parity.py` (`test_a_template_as_inventory_stored_it_equals_its_plan_every_time`); `services/ai-orchestrator/tests/test_device_plan_template.py` (`test_every_single_changed_value_of_a_stored_template_is_seen`, `test_a_number_is_compared_as_a_number`, `test_the_row_is_the_whole_plan_and_its_driver_by_name`, `test_a_template_reported_as_created_stays_so_and_is_compared`); `services/ai-orchestrator/tests/test_device_plan_template_routes.py` (`test_the_step_is_on_record_when_its_request_arrives`, `test_the_template_is_found_on_a_later_page_and_under_its_exact_name`, `test_a_stored_plan_reads_back_and_confirms_from_its_json_alone`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_two_confirms_of_a_template_at_the_same_moment_send_one_import`, `test_the_record_names_the_person_and_the_template_when_its_request_arrives`, `test_no_connection_is_held_while_a_template_is_planned_and_written`); `tests/integration/test_admin_assistant_templates.py` (`test_a_template_is_stored_after_the_confirm_as_it_was_reviewed`)
- **AI-NEW-16.** After the confirm `new_template` carries one of the words of AI-PLAN-13 in
  `result`, with its `reason`, and the stored template's `template_id` once it was read back.
  A template that is not known, since the answer was lost or inventory's database failed on it, is
  looked for at once and at each later opening, for at most 30 seconds. It is `created` when the
  person created it, not before the mark, and it holds what was planned. Another person's, an
  older one, or one of the person's that holds something else and was never changed has taken the
  name: `refused`. One without a creator since the mark, and one of the person's that holds
  something else and was changed, stay `not_known`. With none, a template inventory's database had
  failed on is `refused` with that reason, and one whose answer was lost stays `not_known`. A
  template reported as created stays `created`; when it was changed, is gone, cannot be told from
  another, or could not be read, `reason` says so, and the last is read again at the next opening.
  An `update` or `skip` is `changed_existing`, with a `problem` and a logged error. Nothing is sent
  a second time. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_template_ends.py` (`end_of_import`, `settled_template`, `is_to_be_read`, `template_now`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`settle`, `_look_for_template`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_template.py` (`test_each_end_of_the_import_has_its_word`, `test_a_template_that_was_not_sent_or_refused_whole_was_not_tried`, `test_a_template_not_known_is_settled_by_who_made_it_when_and_what_it_holds`, `test_with_no_template_of_the_name_only_a_reported_failure_is_a_refusal`, `test_what_is_known_is_not_read_again_and_bears_no_device`); `services/ai-orchestrator/tests/test_device_plan_template_routes.py` (`test_each_end_of_a_template_is_said_truly_and_every_row_has_a_result`, `test_a_template_not_known_is_looked_for_at_each_opening_and_never_sent_again`, `test_a_created_template_that_cannot_be_read_back_is_read_at_the_next_opening`, `test_a_failure_of_the_database_is_the_reason_until_the_name_is_read`, `test_a_template_answered_in_another_shape_says_nothing`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_a_reader_and_the_confirm_of_a_template_end_in_either_order`); `tests/unit/test_planned_template_parity.py` (`test_both_services_name_the_parts_the_kinds_and_the_refusals_alike`); `tests/integration/test_admin_assistant_templates.py` (`test_a_template_name_taken_after_the_review_keeps_its_template`)
- **AI-NEW-17.** A confirm that ends at the template, since no device may or can follow, gives every row of the plan its result: a row
  the rehearsal refused keeps its reason, and every other is `not_tried` with why: the template was
  not created, HERD did not know whether it was, or it was not found as it was reviewed. The step
  has the import's 120 seconds and the 30 of the read after it; the import ends by its own limit
  and by the step's, and is not sent after the step's (AI-NEW-9). A confirm that stopped is closed
  as AI-NEW-8 says: a template whose step was marked is `not_known` until it is read, and the rows
  are `not_tried`. The first read that opens such a plan writes `finished_at`, also where nothing
  was left to learn. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`confirm`, `_write_template`, `settle`); `services/ai-orchestrator/app/services/device_plan_results.py` (`results_of_stopped`); `services/ai-orchestrator/app/services/device_plan_inventory.py` (`_send_file`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_template_routes.py` (`test_each_end_of_a_template_is_said_truly_and_every_row_has_a_result`, `test_a_confirm_that_stopped_says_what_inventory_holds`, `test_a_stopped_plan_with_nothing_left_to_learn_still_says_when_it_was_done`, `test_a_confirm_held_up_past_its_time_sends_no_template`, `test_the_request_ends_by_the_steps_time_or_its_own`)
- **AI-NEW-18.** Such a plan is stored in `device_plans` with the template in `new_template`, in
  the place of `template_id` and `template_updated_at`, which are null; the table asks for exactly
  one of the two. `topology_type` is null while the plan holds no devices. The fingerprint covers
  `new_template`, and leaves it out of a plan that has none, which so keeps the fingerprint it was
  stored with. While such a plan holds no devices, `refine` is 409 `plan_has_no_devices` before a
  model is asked, and `again` is 409 `plan_not_finished` and then `nothing_left`. \
  Enforced in: `services/ai-orchestrator/app/models/device_plan.py` (`DevicePlan`); `services/ai-orchestrator/app/services/device_plan.py` (`PlanContent`, `fingerprint`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`refine`, `again`, `content_of`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_template_routes.py` (`test_a_template_altered_in_the_store_is_another_plan`, `test_the_other_routes_answer_a_plan_without_devices_on_purpose`, `test_an_open_plan_of_a_template_is_its_persons_alone`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_plans_stored_before_a_plan_could_create_a_template_stay_as_they_were`, `test_a_plan_is_on_a_stored_template_or_creates_its_own`, `test_a_template_of_every_kind_of_value_reads_back_as_it_was_shown`); `services/ai-orchestrator/tests/test_device_plan.py` (`test_a_plan_from_a_text_keeps_the_fingerprint_it_was_stored_with`)

**Out of scope.** Devices on the planned template (8.21), device groups for them (8.22),
dynamic and port templates, an icon or a poll interval, a password default, and changing a
stored template (issue #2622).

### 8.21 Devices on the template a plan creates

**What it does.** An administrator drafts devices, from a text or from a table, on a template that
is planned and does not exist yet. HERD rehearses the two together, the person reads one plan that
holds both and confirms it once, and HERD creates the template, reads it back, and only then
creates the devices on it (ADR 0020, issue #2622).

**Surfaces.** Route `POST /admin/plans/{id}/devices`
(`services/ai-orchestrator/app/routes/device_plans.py`), the two routes of a table with
`plan_id` (`services/ai-orchestrator/app/routes/device_plan_tables.py`), and the routes of 8.15
for the plan they make. The rehearsal is in
`services/ai-orchestrator/app/services/device_plan_rehearsal.py`, the order of the steps in
`services/ai-orchestrator/app/services/device_plan_flow.py`. The page Create with AI makes,
shows, and confirms such a plan (AI-PLAN-28 to AI-PLAN-32).

**Rules.**

- **AI-NEW-19.** Devices are drafted on the template an open plan of the caller's creates: from a
  text by `POST /admin/plans/{id}/devices` (`topology_type`, `text`), and from a table by the two
  routes of 8.17 with `plan_id` in the place of `template_id`. Neither of the two, or both, is 422
  `template_or_plan`. Each draft is a new plan that holds the template and the devices and names
  the one it came from in `from_plan_id`; the one it came from stays. The rows, the question to the
  model, the rehearsal, and the stored plan are made of the plan's own `new_template`, and no
  template is read from inventory, whatever it holds under that name by then. `refine` changes the
  devices of such a plan and not its template (a plan from a table is not refined, AI-TABLE-12).
  The template is changed only by planning it again (8.20), and that plan has no devices. \
  A plan that is not the caller's or is gone is 404 `plan_not_found`, one that creates no template
  409 `plan_creates_no_template`, one that is confirmed 409 `plan_not_open` (for `refine` too), and
  a template no device can be made from 422 `template_not_usable` (AI-PLAN-4), each before the
  quota, the table, the model, or inventory is asked. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`draft_on_planned`, `planned_basis`, `_on_its_own_template`, `_refuse_unless_open`, `refine`); `services/ai-orchestrator/app/services/device_plan_table_flow.py` (`DraftedOn`); `services/ai-orchestrator/app/routes/device_plans.py` (`draft_devices_on_new_template`); `services/ai-orchestrator/app/routes/device_plan_tables.py` (`the_template`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_on_planned_routes.py` (`test_devices_are_drafted_and_rehearsed_on_the_template_the_plan_creates`, `test_a_stored_template_of_the_name_is_never_drafted_on`, `test_a_template_planned_anew_has_no_devices_of_the_one_before`, `test_a_plan_no_device_can_be_drafted_on_is_refused_before_anything_is_asked`, `test_another_persons_confirmed_plan_is_no_basis`, `test_a_table_the_model_would_map_is_refused_for_its_plan_before_the_quota`, `test_a_draft_on_a_planned_template_counts_against_the_day`, `test_a_table_is_read_for_one_template_and_never_for_two`, `test_the_columns_of_a_table_are_shown_for_the_planned_template`, `test_a_plan_of_a_table_on_a_planned_template_is_not_refined`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_no_connection_is_held_while_devices_go_on_a_planned_template`, `test_many_drafts_on_planned_templates_leave_the_pool_to_others`, `test_a_plan_of_both_reads_back_exactly_as_it_was_shown`); `tests/integration/test_admin_assistant_templates.py` (`test_a_user_drafts_no_device_on_a_planned_template`)
- **AI-NEW-20.** A field the person answered as a secret (AI-NEW-11) is a password field in every
  part that handles a device's values, whatever its kind was: it is in no question to the model
  (AI-PLAN-5), a value under it refuses the model's answer (AI-PLAN-6), a column with its key or
  label as the header is held back (AI-TABLE-5), no mapping and no value for every row reaches it
  (AI-TABLE-7, AI-TABLE-8), and a required one waits for the person, whose typed value goes into
  the body of the devices' import alone (AI-PLAN-12). A field answered as no secret is sent to the
  model, kept, and written as an ordinary value, also where its name is a credential's. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan.py` (`template_fields`, `model_fields`, `read_answer`, `plan_rows`); `services/ai-orchestrator/app/services/device_plan_columns.py` (`held_back_by_header`, `_fault`, `filled_values`); `services/ai-orchestrator/app/services/device_plan_bodies.py` (`rehearsal_items`, `confirmed_items`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_on_planned_routes.py` (`test_a_field_called_a_secret_is_a_password_field_in_every_part`, `test_a_field_called_no_secret_is_an_ordinary_value`)
- **AI-NEW-21.** The template and its devices are rehearsed in one request, `POST
  /import/rehearsal` (INV-BULK-32). What AI-NEW-13 says of the template decides first: unless
  inventory would create it there is no plan, so no stored plan has devices on a template inventory
  refused, or devices that were judged on a stored template of its name. Then each device is judged
  as AI-PLAN-8 and AI-PLAN-17 say, and both halves of the answer have to report exactly what was
  sent. A device inventory refused leaves its name free, so a later row of the same name can be
  accepted; the confirm sends the accepted rows alone, and inventory says the same of those. While
  the rehearsal runs, other requests for the planned names wait for it, and it waits for its turn
  (INV-BULK-33); without an answer within 120 seconds there is no plan. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_rehearsal.py` (`rehearse_template`, `_refuse_unless_created`, `_reasons`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`rehearse_and_store`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_on_planned_routes.py` (`test_no_plan_is_made_unless_both_halves_were_judged`, `test_a_rehearsal_without_an_answer_makes_no_plan`, `test_a_row_the_rehearsal_refused_leaves_its_name_to_a_later_one`, `test_a_line_with_too_many_cells_is_not_rehearsed_on_a_planned_template`, `test_the_name_and_the_topology_type_are_the_same_in_every_request`); `tests/unit/test_planned_devices_parity.py` (`test_what_the_rehearsal_took_is_created_on_the_plans_own_template_as_it_was_shown`, `test_no_device_is_judged_on_a_stored_template_of_the_planned_name`)
- **AI-NEW-22.** The confirm of such a plan judges everything before its first mark, the passwords
  among it, and has to name both counts in `writes` (AI-NEW-14). Then it has two steps. The
  template's is AI-NEW-15. The devices' is marked and sent only when that says that something may
  be made on the template; the id of the template is on record before the mark. Its import is the one
  of AI-PLAN-11: the stored rows the rehearsal accepted, with the passwords. It names the template
  by the id and the `updated_at` of the one answer that was compared with the plan, so a template
  that is replaced, renamed, or changed between the read-back and the end of the import gets no
  device after that (AI-PLAN-11, INV-BULK-34); one that is read back without an `updated_at` counts
  as not read (AI-NEW-16). After the devices' results are stored HERD reads the
  template once more by its id, and where it is gone, differs, or was changed by anybody, the plan's
  `problem` says that it was, and that the plan created no device on it after that, unless it
  already names devices inventory changed (AI-PLAN-17). That tells what no row can: a change after
  the last device. Where the template cannot be read then, `problem` says that it could not be
  checked and that the template and the devices need a look, and a log line names the class of the
  failure. A plan without groups is done before that read, so a reader can see it without the
  `problem` until the read has ended; one with groups is done after its last group (AI-NEW-29).
  Where HERD stopped before the read, the plan says nothing of it.
  Each request is sent once. A plan whose every device was refused creates its template alone, and
  marks no step for the devices. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`confirm`, `_write_template`, `_write_devices`, `_tell_of_a_changed_template`); `services/ai-orchestrator/app/services/device_plan_template_ends.py` (`is_untouched`); `services/ai-orchestrator/app/services/device_plan_bodies.py` (`confirmed_items`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_on_planned_routes.py` (`test_a_confirm_creates_the_template_and_then_the_devices_on_it`, `test_a_template_changed_before_the_devices_are_written_gets_none`, `test_a_template_changed_after_its_last_device_is_told`, `test_the_devices_name_the_template_as_it_was_read_back`, `test_a_template_read_back_without_a_version_gets_no_device`, `test_a_confirm_that_does_not_name_both_writes_nothing`, `test_the_passwords_are_judged_before_the_template_is_written`, `test_a_plan_whose_every_device_was_refused_creates_its_template_alone`, `test_a_name_taken_after_the_review_is_refused_and_keeps_its_owner`, `test_a_plan_altered_in_the_store_is_not_written`, `test_each_step_is_on_record_when_its_request_arrives`, `test_the_fingerprint_of_a_plan_of_both_is_a_fixed_value`); `services/ai-orchestrator/tests/test_device_plan_groups_routes.py` (`test_a_template_that_changed_is_told_and_stops_the_groups`, `test_a_template_that_cannot_be_read_is_told`); `services/ai-orchestrator/tests/test_device_plan_template_routes.py` (`test_each_end_of_a_template_is_said_truly_and_every_row_has_a_result`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_two_confirms_of_both_at_the_same_moment_send_each_request_once`, `test_the_record_names_each_step_of_both_when_its_request_arrives`); `tests/integration/test_admin_assistant_templates.py` (`test_a_template_and_its_devices_are_stored_after_one_confirm`, `test_a_device_name_taken_after_the_review_keeps_its_device`, `test_a_template_name_taken_after_the_review_gets_no_device`)
- **AI-NEW-23.** The template's end is told as AI-NEW-16 says and each device's as AI-PLAN-13 and
  AI-PLAN-14; a lost answer of the devices is looked for on the template this plan created, and a
  device of the name that is older than the mark of their step is not this plan's. A device that was
  not sent is `not_tried`: because of its template (AI-NEW-17), or because HERD stopped before it
  came to it. The plan is closed after the time of every step that was marked (AI-NEW-8), 150
  seconds for the template's and 120 for the devices', each from its mark. Where the template took
  all of its time and a reader closed the plan, the devices are not sent; where nobody did, the mark
  of the devices' step gives the plan time again. Nothing goes on later with a plan that stopped. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`_write_template`, `settle`, `_look_up`); `services/ai-orchestrator/app/services/device_plan_store.py` (`mark_step`, `close_if_stopped`); `services/ai-orchestrator/app/services/device_plan_template_ends.py` (`why_no_device`, `stored_template_id`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_on_planned_routes.py` (`test_each_end_of_the_devices_is_told_beside_a_created_template`, `test_a_lost_answer_is_looked_for_on_the_template_of_the_plan`, `test_a_confirm_of_both_that_stopped_says_what_inventory_holds`, `test_readers_during_a_confirm_see_it_written_and_change_nothing`, `test_devices_are_not_sent_once_a_reader_closed_the_plan`, `test_a_slow_template_gives_the_devices_their_whole_time`, `test_devices_held_up_past_their_time_are_not_sent`, `test_a_browser_that_leaves_between_the_steps_leaves_a_true_record`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_a_reader_beside_the_second_mark_of_a_confirm_excludes_it_or_waits`)
- **AI-NEW-24.** `again` (AI-PLAN-15) plans the devices that were refused or not tried on the
  template that exists by now. One the plan created is read by its id, as it is then, under another
  name too: the new plan is one on a stored template. Where HERD has no id of it, it looks for the
  name first. A stored template equal to the planned one is taken, whoever made it; another one is
  409 `template_name_taken`. With none, the new plan creates the template, unless inventory had
  reported it as created: that one was renamed or deleted since, and the answer is 409
  `template_gone`. A name that cannot be read makes no plan. So a template is never
  created a second time where HERD learned of it; where it did not, and somebody renamed or deleted
  the template since, HERD cannot know of it (section 13). The passwords were kept nowhere and are
  asked for again. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`again`, `_basis_to_plan_again`, `_template_named`); `services/ai-orchestrator/app/services/device_plan_inventory.py` (`not_read`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_on_planned_routes.py` (`test_the_rest_is_planned_on_the_template_that_exists_now`, `test_only_what_was_refused_or_not_tried_is_planned_again`, `test_a_name_that_cannot_be_read_plans_nothing_again`, `test_a_plan_of_both_is_not_planned_again_while_it_is_written`); `tests/integration/test_admin_assistant_templates.py` (`test_a_device_name_taken_after_the_review_keeps_its_device`, `test_a_template_name_taken_after_the_review_gets_no_device`)

**Out of scope.** Device groups for these devices (8.22), more than one new
template in a plan, and going on with a confirm that stopped.

### 8.22 Device groups for the devices of a plan

**What it does.** An administrator names up to five new device groups and says which devices of an
open plan go in each. After one confirm HERD creates the devices, then each group, and puts in it
the devices that were created (ADR 0020, issue #2622). A plan puts only devices it creates into
only groups it creates, so no confirm changes who sees anything that was there before. Nobody is
given access here.

**Surfaces.** Route `POST /admin/plans/{id}/groups`
(`services/ai-orchestrator/app/routes/device_plan_groups.py`), and the routes of 8.15 for the plan it
makes. What is planned and what became of it is in
`services/ai-orchestrator/app/services/device_plan_groups.py`, the order of planning in
`services/ai-orchestrator/app/services/device_plan_group_flow.py`, and the steps of the confirm in
`services/ai-orchestrator/app/services/device_plan_group_steps.py`. No page makes or shows such a
plan yet.

**Rules.**

- **AI-NEW-25.** `POST /admin/plans/{id}/groups` is gated as AI-PLAN-1 and AI-PLAN-2 say; it needs no
  provider, asks no model, and books no tokens. It takes `groups`, one to five, each with `name`, an
  optional `description`, and `devices`: row numbers of the plan, or `all` of the rows a confirm
  creates. A key it does not have, the id of a device, of a group, or of a user group among them, is
  422. It makes a new plan that holds the template and the devices as they were shown, and these
  groups in the place of any the plan had, and that names the plan it came from in `from_plan_id`;
  that one stays. The devices are rehearsed again (AI-PLAN-8, AI-NEW-21). A plan that is not the
  caller's or is gone is 404 `plan_not_found`, one that is confirmed 409 `plan_not_open`, one that
  creates no device 409 `plan_has_no_devices`, and one whose template or driver changed since it was
  made is refused as its confirm would be (AI-PLAN-11, AI-NEW-12). \
  Enforced in: `services/ai-orchestrator/app/routes/device_plan_groups.py` (`plan_new_groups`); `services/ai-orchestrator/app/services/device_plan_group_flow.py` (`plan_groups`, `_as_shown`); `services/ai-orchestrator/app/services/device_plan_groups.py` (`GroupsRequest`, `GivenGroup`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_groups_routes.py` (`test_groups_make_a_new_plan_of_the_same_devices_and_create_nothing`, `test_all_means_each_device_a_confirm_creates`, `test_a_request_of_another_shape_is_refused_and_has_no_place_for_an_id`, `test_the_bounds_of_a_request_are_taken`, `test_only_an_open_plan_of_the_persons_with_a_device_gets_groups`, `test_the_devices_are_rehearsed_again_and_the_template_has_to_be_the_reviewed_one`, `test_groups_need_no_provider_and_no_quota`, `test_the_groups_of_a_plan_are_replaced_whole`); `services/ai-orchestrator/tests/test_device_plan_routes.py` (`test_every_route_is_refused_while_the_setting_is_off`, `test_a_user_is_refused_on_every_route_and_a_superadmin_is_not`); `tests/integration/test_admin_assistant_groups.py` (`test_a_user_names_no_group`)
- **AI-NEW-26.** Inventory has no rehearsal of a group. What HERD checks when the groups are named:
  a name is 1 to 100 characters after the white space at its ends is taken off, and is shown as it
  will be stored; a description is at most 2000, and a blank one is none; no two groups of the plan
  have one name (`group_named_twice`); each group has a device (`group_without_devices`), each row
  is one the rehearsal accepted (`group_row_not_created`), and no row is named twice
  (`device_in_two_groups`), each 422; and inventory has no group of the name, 409
  `group_name_taken`. Names are compared letter by letter, as inventory does (INV-GRP-2): another
  case, another inner space, or another Unicode form is another name. The names are read from the
  whole list, 500 a page; where it cannot be read there is no plan. HERD does not know before the
  write whether a name is still free at the confirm, nor whether each device will exist. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_groups.py` (`planned_groups`, `refuse_taken`, `GROUP_NAME_MAX_LENGTH`, `GROUP_DESCRIPTION_MAX_LENGTH`, `GROUP_DEVICES_MAX`); `services/ai-orchestrator/app/services/device_plan_group_flow.py` (`_stored_names`); `services/ai-orchestrator/app/services/device_plan_inventory.py` (`stored_groups`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_groups_routes.py` (`test_groups_that_cannot_be_made_make_no_plan`, `test_a_name_that_is_not_letter_by_letter_a_stored_one_is_free`, `test_a_blank_description_is_none`, `test_half_a_character_is_refused`, `test_a_name_on_a_later_page_of_the_list_is_found`, `test_names_that_cannot_be_read_make_no_plan`); `tests/unit/test_planned_group_parity.py` (`test_both_services_hold_the_same_bounds_and_the_same_sentence`, `test_a_name_the_check_calls_free_is_created_as_planned_and_a_taken_one_refused`); `tests/integration/test_admin_assistant_groups.py` (`test_the_check_of_a_name_is_what_inventory_does_with_it`)
- **AI-NEW-27.** A request that puts devices in a group holds only ids of devices its own confirm
  created, each once, and goes only to a group the same confirm created; the one exception, which
  touches nothing that was there before the confirm, is something the same person makes under a
  planned name while the confirm runs (section 10). The request of a plan, the plan, and its answer
  have no place to name either by an id. A device's id is taken from inventory's list of the devices
  on the plan's template, created by the person since the devices' step was marked, for a row that
  is `created`; it is on record before the first group is marked. A group's id is taken from the
  answer of its create, when that names this person's group of this name, or after a lost answer by
  AI-NEW-30; on a 409 there is none, and no device is sent. Devices are put only in a group that
  had, where HERD read it, no device, no user group, the planned description, and no change by
  anybody. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_groups.py` (`created_ids`, `member_ids`, `end_of_create`, `settled_group`, `fillable_id`); `services/ai-orchestrator/app/services/device_plan_group_steps.py` (`_store_ids`, `_read_ids`, `_fill`); `services/ai-orchestrator/app/services/device_plan_inventory.py` (`send_members`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_groups_routes.py` (`test_an_answer_that_names_a_group_this_confirm_did_not_create`, `test_a_name_taken_between_the_review_and_the_create_gets_no_member`, `test_a_group_found_after_a_lost_answer_is_filled_only_as_it_was_created`, `test_a_group_renamed_or_deleted_after_its_create_is_not_looked_for_by_name`, `test_a_device_this_confirm_did_not_create_is_in_no_request`, `test_no_other_group_and_no_stored_device_is_touched_by_any_end`, `test_the_parts_are_written_in_order_each_once_and_exactly_as_shown`, `test_five_hundred_devices_in_one_group_and_in_five`); `tests/unit/test_planned_group_parity.py` (`test_inventorys_real_answers_read_as_what_they_are`); `tests/integration/test_admin_assistant_groups.py` (`test_a_group_name_taken_after_the_review_gains_no_device`)
- **AI-NEW-28.** Who sees the devices. A new group has no user group, so only administrators see its
  devices until somebody gives a user group access on the Device Groups page. A device that is put
  in no group stays in `No Pool` (INV-DEV-4), and so does one whose group was not created. Every
  device joins `No Pool` when it is created and leaves it when it joins another group (INV-GRP-5), so
  from the devices' step to the step of its group's members people who have access to `No Pool` can
  see it; the order is inventory's, and HERD does not hide it. Each group in the plan's answer says
  all of this in `who_sees`. \
  Enforced in: `services/ai-orchestrator/app/schemas/device_plan_groups.py` (`NewGroup`, `WHO_SEES_TEXT`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_groups_routes.py` (`test_groups_make_a_new_plan_of_the_same_devices_and_create_nothing`); `tests/integration/test_admin_assistant_groups.py` (`test_a_template_its_devices_and_two_groups_are_stored_after_one_confirm`)
- **AI-NEW-29.** The confirm has to name all three counts in `writes` (AI-NEW-14), also for groups on a
  stored template. It goes on after the devices: those without an answer are looked for at once; in a
  plan that creates its template that is read once more (AI-NEW-22), and where it changed or could
  not be read no group is created (a stored template is not read again: its import refuses the rows
  after a change, and the groups get the devices created before it); the ids are read; and then one
  group after the other, its create and its members, each marked before it is sent (AI-NEW-7) and sent once. Not side by side: each
  request writes the memberships of `No Pool` too. The plan is done after the last step and not
  before. The groups are in the plan as they will be sent and under its fingerprint, which leaves
  them out of a plan that has none, so that one keeps the fingerprint it was stored with. The
  answer of such a plan carries `groups`, their number, in the list as well, and `new_groups`; every
  other plan's answer has neither key, and Create with AI refuses an answer with `new_groups` as one
  it cannot show. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`confirm`, `writes_of`, `_write_devices`, `_tell_of_a_changed_template`); `services/ai-orchestrator/app/services/device_plan_group_steps.py` (`write_groups`, `_create`, `_fill`); `services/ai-orchestrator/app/services/device_plan_inventory.py` (`send_group`, `send_members`); `services/ai-orchestrator/app/services/device_plan.py` (`PlanContent`, `fingerprint`); `services/ai-orchestrator/app/schemas/device_plan.py` (`PlanSummary`, `PlanResponse`); `frontend/src/lib/devicePlans.ts` (`isWhole`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_groups_routes.py` (`test_a_confirm_that_does_not_name_every_count_writes_nothing`, `test_the_fingerprint_covers_the_groups_and_leaves_them_out_of_a_plan_without_any`, `test_groups_altered_in_the_store_are_another_plan`, `test_a_template_that_changed_is_told_and_stops_the_groups`, `test_a_template_changed_before_the_devices_leaves_the_groups_untried`, `test_a_template_changed_between_two_devices_refuses_the_rest`, `test_a_stored_template_changed_after_its_devices_stops_no_group`, `test_the_plan_is_done_only_after_the_last_member_step`, `test_only_the_last_write_of_a_confirm_makes_the_plan_done`, `test_every_request_for_a_group_carries_the_callers_token_and_no_other`, `test_no_typed_password_is_in_a_request_for_a_group_or_in_the_record`); `services/ai-orchestrator/tests/test_device_plan_groups_live_pg.py` (`test_two_confirms_at_the_same_moment_send_each_request_once`, `test_no_connection_is_held_in_any_wait_for_the_groups`, `test_a_plan_with_groups_reads_back_exactly_as_it_was_shown`); `frontend/src/test/lib/devicePlans.test.ts` (`a plan that creates device groups, %s, is none the page can show, and the list still reads it`); `frontend/src/test/pages/CreateWithAIPage.test.tsx` (`a plan that creates a device group is in the list, and opened it is neither shown nor confirmed`)
- **AI-NEW-30.** Each group, and each of its rows as a member, says one of: `created`, for a member
  that it is in the group; `refused`, a 4xx, with inventory's reason, in which a device is named and
  not its id; `not_known`, a lost answer, a 5xx, or an answer that is not the one to this request; and
  `not_tried`. A group that is not known is looked for by its exact name at once and at each later
  opening: it is this plan's when the person created it, not before its step was marked; any other
  group of the name, one without a creator too, refuses it; with none it stays not known. A member
  that is not known is looked for in the group: one that is there is `created`, one that is not stays
  not known. Each look takes at most 30 seconds. `not_tried` says why: none of the group's devices
  was created, was found, or is known to be created, the ids could not be read, the template changed
  or could not be read, the group was not created, not known, or changed, or HERD stopped before. A
  device that was not created is not tried as a member, and the others of its group are. Nor is one
  without an id when the ids are read: `created` by then, HERD did not find it on its template; not
  known by then, since its name could not be read or no device had it, HERD did not know whether
  it was created. What was known then is on record, so a later opening that learns of the device
  gives no other reason. Where a device of the group that is `created` or `not_known` is not
  `created` as a member, the reason of the group ends with one sentence on what to do by hand: a
  created device is in `No Pool` until it is put in a group, and the group can be finished on the
  Device Groups page. For a group that was refused it says only that a device can be put in a group
  there, since the name may be another group's. The sentence is gone once no such device is left. A
  group that was refused or is not known keeps no other group from
  being created, and nothing is rolled back. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_groups.py` (`end_of_create`, `settled_group`, `end_of_add`, `settled_members`, `without_id`, `why_not_tried`, `groups_now`, `FINISH_BY_HAND_TEXT`, `GROUP_BY_HAND_TEXT`); `services/ai-orchestrator/app/services/device_plan_group_steps.py` (`_store_ids`, `look_again`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`settle`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_groups_routes.py` (`test_each_end_of_a_group`, `test_each_end_of_the_members`, `test_a_refusal_names_a_device_and_not_its_id`, `test_a_member_not_known_is_looked_for_at_each_opening`, `test_a_group_not_known_is_looked_for_at_each_opening_and_never_filled_later`, `test_another_admin_who_opens_the_plan_learns_the_same`, `test_a_group_gets_the_devices_that_were_created`, `test_after_a_template_that_bears_no_device_nothing_is_tried`, `test_after_devices_that_were_not_created_no_group_is_tried`, `test_devices_that_are_not_known_are_in_no_group`, `test_a_device_left_out_says_whether_it_was_not_found_or_not_known`, `test_a_record_without_what_was_known_of_a_device_left_out_reads`, `test_a_group_with_a_device_left_out_says_what_to_do_by_hand`, `test_ids_that_cannot_be_read_stop_the_groups`)
- **AI-NEW-31.** The step of a group and the step of its members have 90 seconds each, 60 for the
  request and 30 to look for what had no answer; in a plan with groups the devices' step has 210, the
  import's 120 and 90 to read what the groups need. A request ends by its step's time and is not sent
  after it (AI-NEW-9). A confirm that stopped is closed after the time of every step it marked
  (AI-NEW-8): what was not marked was not tried and never will be, and a later opening only reads. So
  a group that is found later stays empty, and its devices stay in `No Pool`. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_group_steps.py` (`STEP_SECONDS`, `write_groups`); `services/ai-orchestrator/app/services/device_plan_flow.py` (`_devices_seconds`); `services/ai-orchestrator/app/services/device_plan_inventory.py` (`_send_json`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_groups_routes.py` (`test_the_words_are_true_against_what_inventory_holds`, `test_a_reader_that_closed_the_plan_ends_the_confirm`, `test_a_step_held_up_past_its_time_sends_nothing`, `test_a_request_ends_by_the_steps_time_or_its_own`, `test_the_time_of_each_step_covers_its_request_and_what_follows_it`); `services/ai-orchestrator/tests/test_device_plan_groups_live_pg.py` (`test_a_reader_beside_the_mark_of_a_step_excludes_it_or_waits`, `test_readers_during_a_confirm_see_it_written_and_change_nothing`)
- **AI-NEW-32.** No other route carries a group over. `refine` and devices drafted on the plan's
  template make a plan without groups, since a group names rows by number and a remark changes the
  rows; `again` (AI-PLAN-15) plans devices alone, in every state of the groups, and is 409
  `nothing_left` where only a group was refused. Devices that exist are put in a group on the Device
  Groups page. The groups are stored in `device_plans.new_groups` and counted in `group_count`; a
  plan stored before has none and reads as it did. Going back from that table deletes the open plans
  with groups and refuses while a confirmed one is stored. It locks the table before it counts them,
  so a confirm that is under way then is waited for and counted; the migration before it, 0011, does
  the same for plans that create a template. \
  Enforced in: `services/ai-orchestrator/app/services/device_plan_flow.py` (`Basis`, `rehearse_and_store`); `services/ai-orchestrator/app/models/device_plan.py` (`DevicePlan`); `services/ai-orchestrator/migrations/versions/0012_device_plans_create_groups.py` (`downgrade`); `services/ai-orchestrator/migrations/versions/0011_device_plans_create_a_template.py` (`downgrade`) \
  Pinned by: `services/ai-orchestrator/tests/test_device_plan_groups_routes.py` (`test_refine_leaves_the_groups_out`, `test_devices_drafted_on_its_template_leave_the_groups_out`, `test_again_plans_devices_and_no_group`, `test_again_has_nothing_to_plan_when_only_a_group_was_refused`); `services/ai-orchestrator/tests/test_device_plan_groups_live_pg.py` (`test_plans_stored_before_a_plan_could_create_groups_stay_as_they_were`, `test_a_plan_a_release_before_this_one_stores_beside_it_creates_no_group`, `test_a_plan_confirmed_while_the_migration_goes_back_is_not_deleted`); `services/ai-orchestrator/tests/test_device_plans_live_pg.py` (`test_a_template_confirmed_while_its_migration_goes_back_is_not_deleted`)

**Out of scope.** A stored device in a new group and a new device in a stored group, since either
changes who sees what; user groups and access (slice 5 of #2589); a page (issue #2622); and filling
a group later that a confirm left empty.

## 9. Errors

FastAPI validation errors (422) carry `detail` as a list of `{loc, msg, type}`; every
other error carries `detail` as a string or the object shown. Streamed failures after the
stream opens are `error` frames, listed at the end.

| Status | Error key or detail | When | Rule |
|---|---|---|---|
| 400 | `Too many files: limit is <N>, got <M>` | more file parts than `UPLOAD_MAX_FILES` | AI-UPLOAD-1 |
| 400 | `File '<name>' exceeds limit of <N> bytes` or `Upload total exceeds limit of <N> bytes` | an upload past a size cap | AI-UPLOAD-2 |
| 400 | `Unsupported file type '<ext>' for <name>. Accepted: ...`, `Failed to parse PDF (<ExceptionClass>)`, `Failed to read tgz archive (<ExceptionClass>)` | an upload that cannot be extracted; for a tgz the class is `ReadError` or another tar error, or `RecursionError` for a run of consecutive pax or long-name headers too long for the reader | AI-UPLOAD-4, AI-UPLOAD-5, AI-UPLOAD-10 |
| 400 | `The tgz archive has a tar header record over 1048576 bytes (a pax extended header or GNU long name); nothing was extracted` | a tgz upload holding a pax or GNU long-name header over the tar read bound | AI-UPLOAD-8 |
| 400 | `The tgz archive has more than 10000 entries; nothing was extracted` | a tgz upload of more than 10,000 members | AI-UPLOAD-11 |
| 400 | `The tgz archive extends past 104857600 bytes uncompressed; nothing was extracted` | a tgz upload the reader would have to read or skip past 100 MiB of, decompressed | AI-UPLOAD-12 |
| 400 | `The tgz archive has more than 65536 bytes of pax extended headers and GNU long names in front of one member; nothing was extracted` | a tgz upload whose extended headers in front of one member declare more than 64 KiB together | AI-UPLOAD-15 |
| 400 | `The tgz archive has more than 4096 bytes of pax global headers; nothing was extracted` | a tgz upload whose pax global headers declare more than 4 KiB together | AI-UPLOAD-15 |
| 400 | `The tgz archive has a sparse member, which is not supported; nothing was extracted` | a tgz upload holding a GNU sparse member in any format | AI-UPLOAD-16 |
| 400 | `The PDF needs more memory to read than the reader allows; nothing was extracted` | the PDF reader's child ran out of its address space | AI-UPLOAD-19, AI-UPLOAD-21 |
| 400 | `The PDF reader was ended by the kernel (memory or hard CPU limit); nothing was extracted` | the PDF reader's child was ended by a signal the service did not send | AI-UPLOAD-19, AI-UPLOAD-21 |
| 400 | `The PDF needs more than 20 seconds of processing to read; nothing was extracted` | the PDF reader's child ran out of CPU time | AI-UPLOAD-19, AI-UPLOAD-21 |
| 400 | `The PDF took longer than 30 seconds to read; nothing was extracted` | the PDF reader's child was killed at the wall-clock deadline | AI-UPLOAD-20, AI-UPLOAD-21 |
| 400 | `PDF extraction not available: pdfplumber is not installed` | the PDF reader cannot import pdfplumber | AI-UPLOAD-21 |
| 400 | `The tgz archive needs more memory to read than the reader allows; nothing was extracted` | the tgz reader's child ran out of its address space | AI-UPLOAD-26, AI-UPLOAD-27 |
| 400 | `The tgz reader was ended by the kernel (memory or hard CPU limit); nothing was extracted` | the tgz reader's child was ended by a signal the service did not send | AI-UPLOAD-26, AI-UPLOAD-27 |
| 400 | `The tgz archive needs more than 5 seconds of processing to read; nothing was extracted` | the tgz reader's child ran out of CPU time | AI-UPLOAD-26, AI-UPLOAD-27 |
| 400 | `The tgz archive took longer than 15 seconds to read; nothing was extracted` | the tgz reader's child was killed at the wall-clock deadline | AI-UPLOAD-26, AI-UPLOAD-27 |
| 500 | `The PDF reader failed; nothing was extracted` | the PDF reader's child could not start, could not apply its limits, or broke its protocol | AI-UPLOAD-19, AI-UPLOAD-20, AI-UPLOAD-21 |
| 500 | `The tgz reader failed; nothing was extracted` | the tgz reader's child could not start, could not apply its limits, broke its protocol, or met an error its walk does not name | AI-UPLOAD-26, AI-UPLOAD-27 |
| 503 | `The PDF reader is busy; try again shortly` | no PDF reader slot came free within 30 seconds, eight reads already wait, or the caller already has a PDF read in flight | AI-UPLOAD-22 |
| 503 | `The file reader is busy; try again shortly` | no slot of the `file` pool (tgz children and in-process reads) came free within 30 seconds, eight reads already wait, or the caller already has a tgz read in flight | AI-UPLOAD-22 |
| 400 | `start must not be after end` or `date range too large; max 366 days` | bad usage report range | AI-QUOTA-8 |
| 401 | `Not authenticated` or `Could not validate credentials` | no token or a bad token on any route but status, health, and version | AI-GEN-1, AI-COMMIT-1, AI-STREAM-1, AI-QUOTA-6, AI-QUOTA-8 |
| 403 | `Admin or superadmin role required` | identity, usage, recipe, or device plan routes as a user | AI-IDENT-1, AI-QUOTA-8, AI-RECIPE-2, AI-PLAN-2 |
| 403 | `AI recipe authoring is disabled` | a recipe route with the flag off | AI-RECIPE-1, AI-RECIPE-3 |
| 403 | `{"error": "purpose_classification_disabled", "message": "Purpose classification is disabled"}` | a purpose route with the flag off | AI-PURPOSE-1 |
| 403 | `Invalid internal token` | internal route with a wrong token | AI-PURPOSE-2 |
| 404 | `Reservation not found` | first assistant turn when reservations answers 404 (not owner, or unknown) | AI-CONV-1 |
| 404 | `Conversation not found` | a `conversation_id` that is unknown, another user's, or another reservation's | AI-CONV-4 |
| 404 | `Recipe draft not found` | refine or read of an unknown draft | AI-RECIPE-10 |
| 409 | `No device templates with available devices that you can see. ...` (with a window, the second sentence starts `Try another window`) | generate with nothing available | AI-GEN-4 |
| 409 | `Inventory shifted: ...` or `Inventory shifted during generation: ...` | candidates vanished between summary and resolution | AI-RESOLVE-2 |
| relayed 4xx | `Failed to create topology: <detail>`, `Failed to save canvas: <detail>`, `Failed to validate topology: <detail>`, `Failed to create reservation: <detail>` | cabling or reservations refused a commit step; one after the topology create, as a 502 or 503 of such a step, ends with `The new topology "<name>" could not be deleted and may be left ...` when its rollback did not succeed | AI-COMMIT-8, AI-COMMIT-9, AI-COMMIT-11, AI-COMMIT-13, AI-COMMIT-21 |
| 409 | `{"error": "reservation_window_conflict", "message": "Failed to create reservation: <detail>", "conflicts": [...]}`, with `topology_left` when the topology could not be deleted | reservations refused the create with a window conflict whose list is in shape | AI-COMMIT-11, AI-COMMIT-13 |
| 422 | validation list | a body or form outside its schema (prompt, a window time that is not a date and time, commit body, question, purpose bounds) | AI-GEN-1, AI-COMMIT-2, AI-CONV-11, AI-PURPOSE-4 |
| 422 | `start_time and end_time must be given together`, `end_time must be after start_time`, or `<field> must fall between ... once converted to UTC` | a generate window with one time, an empty window, or a time with no UTC equivalent; the last also for a commit | AI-GEN-1, AI-COMMIT-2 |
| 422 | `start_time is too far in the past (more than <grace>s before now)`, `start_time is too far in the future (more than <bound> after now)`, or `reservation duration exceeds the maximum of <cap>s` | a generate or commit window a reservation create would refuse | AI-GEN-1, AI-COMMIT-2 |
| 422 | `Reservations refused the requested window; no topology was generated. Change the start or end time.` | reservations' availability read answered 400 or 422 for a generate window | AI-GEN-19 |
| 422 | the config validator's message, prefixed with the role | a commit device config that fails validation | AI-COMMIT-3 |
| 422 | `Failed to create reservation: <roles> not found in inventory` | a commit carrying a configuration names a device inventory does not answer the caller for (reservations answers the same for any commit, AI-COMMIT-11) | AI-COMMIT-22 |
| 422 | `{"error": "topology_unconnectable", "pairs": [...], "message": "..."}` | no wireable device choice after repairs | AI-RESOLVE-14 |
| 422 | `{"error": "topology_mixed_types", "groups": [...], "message": "..."}` | resolved devices of more than one topology type after repairs | AI-GEN-15 |
| 422 | `{"error": "topology_unwireable", "invalid_edges": [...], "message": "..."}`, with `topology_left` when the topology could not be deleted | cabling's validate answered `valid: false` at commit, or reservations refused the create with `unreachable_edges` in shape | AI-COMMIT-10, AI-COMMIT-11, AI-COMMIT-13 |
| 429 | `{"limit", "used", "remaining": 0, "reset_at"}` | daily quota reached | AI-QUOTA-2, AI-CONV-12, AI-RECIPE-4, AI-PURPOSE-3 |
| 429 | `{"error": "conversation_busy", "message": "..."}` | a question in a conversation whose last question is still being answered | AI-CONV-14 |
| 429 | `{"error": "too_many_turns", "message": "..."}` | a question of a person who has three being answered | AI-STREAM-9 |
| 502 | `AI returned no usable response`, `AI call failed`, `AI returned a response that did not match the expected schema` | generation model failure | AI-GEN-7, AI-GEN-8, AI-GEN-9, AI-GEN-17 |
| 502 | `The AI's answer was too long and was cut off, so ...` | the model's answer stopped at a limit: generation, a recipe draft or refinement, the identity suggestion, a classification | AI-PROV-23, AI-GEN-23, AI-RECIPE-13, AI-IDENT-3, AI-PURPOSE-12 |
| 502 | `AI referenced unknown templates: ...`, `AI proposed more devices than are available: ...`, `AI returned duplicate role names: ...`, `Edge references unknown role: ...`, `AI proposed a self-loop edge ...`, `AI proposed an element_to_element edge ...`, `AI proposed a duplicate edge ...` | a proposal mistake left after the last repair | AI-GEN-10, AI-GEN-11 |
| 502 | `Unexpected upstream failure (<ExceptionClass>)` | unexpected exception during commit | AI-COMMIT-12 |
| 502 | `Failed to create topology: cabling's answer could not be read. ...` | the commit's topology create succeeded with a body that holds no readable id | AI-COMMIT-8 |
| 502 | `Failed to create topology: cabling could not be reached. ...` | the commit's topology create was never sent | AI-COMMIT-8 |
| 502 | `Failed to create topology: no answer came from cabling. ...` | it may have been sent and got no answer | AI-COMMIT-8 |
| 502 | `Failed to create topology: cabling answered HTTP <status>. ...` | a 5xx or a redirect, which does not say whether the topology was stored | AI-COMMIT-8 |
| 502 | `Failed to create reservation: reservations could not be reached. ...` | the commit's reservation create was never sent; the topology was deleted, or the answer says that it may be left | AI-COMMIT-12, AI-COMMIT-13 |
| 502 | `The reservation may have been booked: no clear answer came from reservations, ...` | it may have been sent and got no answer, a 5xx other than 500 and 503, or a redirect; the topology was kept | AI-COMMIT-12 |
| 502 | `The reservation was booked, but reservations' answer could not be read. ...` | the commit's reservation create answered 2xx with a body that holds no readable id, and cabling refused the topology's delete because a reservation holds it; both stand | AI-COMMIT-11 |
| 502 | `Failed to create reservation: reservations' answer could not be read. ...` | the same, and the topology was deleted: nothing was booked | AI-COMMIT-11 |
| 502 | `The reservation may have been booked: reservations' answer could not be read, ...` | the same, and the delete gave no answer or another one: not known | AI-COMMIT-11 |
| 502 | the last three, with `reservations answered with an error (HTTP 500)` in place of `reservations' answer could not be read` | the commit's reservation create answered 500, by what became of the topology's delete | AI-COMMIT-11 |
| 502 | `Assistant call failed`, followed by the turn's writes when a turn that made any could not be saved | buffered assistant model failure with no side effect, or a turn that could not be saved | AI-TURN-5, AI-TURN-11, AI-TURN-13 |
| 502 | `AI suggestion failed` or `AI returned a malformed suggestion` | identity model failure or bad answer | AI-IDENT-3, AI-IDENT-4 |
| 502 | `AI recipe drafting failed` | recipe model failure | AI-RECIPE-13 |
| 502 | `The AI gave no draft that could be read, so ...` | no attempt of a recipe draft or refinement gave a `driver.py` | AI-RECIPE-9, AI-RECIPE-13 |
| 502 | `AI classification failed` or `Purpose classifier returned no usable distribution` | purpose model failure | AI-PURPOSE-10, AI-PURPOSE-12 |
| 503 | `AI orchestrator is not configured` | provider unconfigured or not constructible | AI-PROV-2, AI-PROV-3 |
| 503 | `Purpose classification could not be started` | the internal purpose route failed before it asked a model | AI-PURPOSE-14 |
| 503 | `AI provider is unreachable` | provider transport failure | AI-PROV-10, AI-GEN-9, AI-TURN-5, AI-RECIPE-13, AI-PURPOSE-12 |
| 503 | `Could not verify cabling paths; no topology was generated. Retry the request.` | pathfind batch failed | AI-RESOLVE-6 |
| 503 | `Could not read inventory; no topology was generated. Retry the request.` | inventory failed the summary or candidate read | AI-GEN-2, AI-RESOLVE-3 |
| 503 | `Could not check device availability for the requested window; no topology was generated. Retry the request.` | reservations' availability read failed for a generate window | AI-GEN-19 |
| 503 | `Could not read the reservation or its devices; retry the request.` | reservations or inventory failed the first-turn seed read | AI-CONV-3 |
| 503 | `Failed to fetch devices` (no answer to the request), `...: inventory answered HTTP <status>` (5xx), or `...: inventory's answer could not be read` | the device read of a commit carrying a configuration | AI-COMMIT-22 |
| 503 | `Failed to fetch ports for <role>` (transport or the port reads' deadline), `...: inventory answered HTTP <status>` (5xx), or `...: inventory's answer could not be read` | port lookup 5xx, unreadable 200, transport, or deadline at commit | AI-COMMIT-6 |
| 503 | `Failed to validate topology wireability: ...` | validate unreachable, 5xx, or unreadable | AI-COMMIT-9 |
| 503 | `Recipe validator is unreachable` | execution validate-package failed | AI-RECIPE-8 |
| 504 | `The AI model did not answer in time; no topology was generated. Retry the request.` | a generation model request past its timeout or the deadline | AI-GEN-22 |
| 504 | `Assistant did not respond within <N>s` | buffered assistant deadline with no side effect and no write of unknown outcome | AI-TURN-5 |
| 504 | `Reservation seed gather exceeded its deadline` | seed read past 30 seconds | AI-CONV-1 |
| 403 | `The AI assistant for administrators is disabled` | a device plan route with the setting off | AI-PLAN-1 |
| 422 | `{code, message}`: `template_not_usable`, `no_devices`, `too_many_devices`, `password_missing`, `unknown_password_field` | a device plan that cannot be made, or a confirm without the right passwords | AI-PLAN-4, AI-PLAN-6, AI-PLAN-12 |
| 422 | `{code, message}`: `part_unknown`, `part_repeated`, `table_not_text`, `table_not_read`, `separator_unclear`, `no_header_line`, `header_over_lines`, `no_rows`, `too_many_rows`, `too_many_columns`, `no_name_column`, `header_line_needed`, `mapping_not_usable`, `no_row_to_check`, `template_or_plan` | a table that cannot be read, a mapping that cannot be used, or a table for no template or for two | AI-TABLE-3, AI-TABLE-4, AI-TABLE-7, AI-TABLE-8, AI-TABLE-10, AI-TABLE-13, AI-NEW-19 |
| 413 | the shared `body_too_large` list | a table over 1 MiB | AI-TABLE-3 |
| 502 | `{code, message}`: `mapping_unreadable` | the assistant's answer is no whole mapping of the offered columns | AI-TABLE-7 |
| 502 | `{code, message}`: `proposal_unreadable` | the assistant's answer is no whole structure of a template | AI-NEW-3 |
| 422 | `{code, message}`: `too_many_fields` | a proposed template of more than 10 sections or 60 fields | AI-NEW-3 |
| 409 | `{code, message}`: `made_from_a_table` | the refinement of a plan made from a table | AI-TABLE-12 |
| 404 | `{code, message}`: `template_not_found`, `plan_not_found` | a device plan's template or the plan itself | AI-PLAN-11, AI-PLAN-16 |
| 409 | `{code, message}`: `another_plan`, `template_changed`, `template_gone`, `nothing_to_create`, `plan_not_finished`, `nothing_left` | a confirm, a refinement, or a plan of the rest that no longer fits | AI-PLAN-9, AI-PLAN-11, AI-PLAN-15 |
| 422 | `{code, message}`: `field_not_answered`, `field_answers_differ`, `password_field_has_a_value`, `driver_not_usable`, `template_refused` | a new template whose answers, driver, or content make no plan | AI-NEW-11, AI-NEW-12, AI-NEW-13 |
| 404 | `{code, message}`: `driver_not_found` | the driver of a new template | AI-NEW-12 |
| 409 | `{code, message}`: `not_all_shown`, `driver_changed`, `plan_has_no_devices` | a confirm that does not name all the plan creates, one whose driver was renamed, deleted, or made one of a hypervisor, or the refinement of a plan without devices | AI-NEW-12, AI-NEW-14, AI-NEW-18 |
| 409 | `{code, message}`: `plan_creates_no_template`, `plan_not_open`, `template_name_taken` | devices drafted on a plan that creates no template or is confirmed, or a plan of the rest whose template's name another one has | AI-NEW-19, AI-NEW-24 |
| 409 | `{code, message}`: `group_name_taken`, `plan_not_open`, `plan_has_no_devices` | groups named for a plan that is confirmed or creates no device, or one whose name inventory has | AI-NEW-25, AI-NEW-26 |
| 422 | `{code, message}`: `group_named_twice`, `group_without_devices`, `group_row_not_created`, `device_in_two_groups` | groups that do not fit each other or the plan | AI-NEW-26 |
| 502 | `{code, message}`: `assistant_failed`, `answer_cut`, `answer_unreadable`, `answer_held_a_password`, `list_not_checked`, `create_only_not_honored` | a draft or a template's proposal (the first two) with no usable answer, or a list or a new template inventory did not check | AI-PLAN-6, AI-PLAN-8, AI-PLAN-17, AI-NEW-3, AI-NEW-13 |
| 401, 403, 503 | `{code, message}`: `inventory_refused`, `inventory_unreachable` | inventory refused the read of the template or of a new one's driver, or did not answer it | AI-PLAN-11, AI-NEW-12 |
| SSE `error` | `Assistant did not respond within <N>s`, `AI provider is unreachable`, `Assistant call failed`, `Assistant produced no answer` | a streamed turn failed with no side effect and no write of unknown outcome, or could not be saved (`Assistant call failed`, then its writes) | AI-STREAM-4, AI-TURN-11, AI-TURN-13 |

Successes that report a failure inside: an assistant turn whose later step failed after a
write landed, or may have landed, answers 200 with `incomplete` set (AI-TURN-6); a commit whose config push
failed answers 200 with `failed` entries in `config_results`, and one whose push got no
answer, or one that could not be read or does not say what was done, or was not reached by the deadline with `unknown` or
`skipped` entries carrying an `error` (AI-COMMIT-16, AI-COMMIT-17, AI-COMMIT-20); a write tool
whose 2xx could not be read is a successful call with `answer_unreadable` (AI-WRITE-5); a tool refusal
is an `is_error` tool result, not an HTTP error (AI-TOOL-2).

## 10. Interactions with other services

Calls into this area are in section 7. All user-path calls forward the caller's JWT.

| Direction | Peer | Call | Purpose | On failure |
|---|---|---|---|---|
| Out | LLM provider | the provider SDK (`messages.create`, `messages.stream`, or `chat.completions.create`) | every model call | Unreachable: 503 (or `incomplete` / SSE `error`). Other errors: 502. Timeout inside the assistant: `AIError`, then AI-TURN-5 or AI-TURN-6 |
| Out | inventory | `GET /templates`, `GET /devices` (JWT) | generation summary | Fail closed: 503, pinned detail (AI-GEN-2) |
| Out | inventory | `GET /devices?template_id&status=AVAILABLE&dut_only` (JWT) | resolver candidates | Fail closed: 503, pinned detail (AI-RESOLVE-3) |
| Out | inventory | `GET /devices?template_id&dut_only&limit=500` (JWT) | windowed summary and candidates | Fail closed: 503, pinned detail (AI-GEN-18, AI-RESOLVE-16) |
| Out | reservations | `POST /availability` (JWT, 15 s) | windowed summary and candidates | Fail closed: 503, pinned detail, no fallback to status; a 400 or 422: 422, pinned detail (AI-GEN-19) |
| Out | cabling | `POST /pathfind/batch` (JWT) | resolver reachability | Fail closed: 503 (AI-RESOLVE-6) |
| Out | inventory | `POST /devices/batch` (JWT, one per commit carrying a configuration) | the commit's devices exist and are visible to the caller | Fail closed before anything is judged or written: 503 for any error of the request, a 5xx, or an unreadable 200; another refusal is relayed (AI-COMMIT-22) |
| Out | inventory | `GET /devices/{id}/ports` (JWT) | element attachment port at commit | 404 and other 4xx: no ports, attachment dropped. 5xx, an unreadable 200, and transport: fail closed, 503 before anything is written (AI-COMMIT-6) |
| Out | cabling | `POST /topologies`, `PUT /topologies/{id}`, `POST /topologies/{id}/validate`, `DELETE /topologies/{id}` (JWT) | commit and rollback | Create and save: relayed status. Validate: fail closed, 503. Delete: logged, never raised, and the answer names a topology it did not delete (AI-COMMIT-13) |
| Out | reservations | `POST /` (JWT) | commit's reservation, awaited for 163 seconds | Relayed status; topology rolled back. An unreadable 2xx answer or a 500: 502, worded by the outcome of the topology's delete (AI-COMMIT-11). No answer: 502, topology kept, no delete sent (AI-COMMIT-12). Never sent: 502, delete sent; it is refused while reservations is down, and the answer says so (AI-COMMIT-12) |
| Out | execution | `POST /execute` (JWT) | optional config push | Recorded per device as `failed`, or `unknown` when the outcome is not known; commit stands (AI-COMMIT-16, AI-COMMIT-17) |
| Out | reservations | `GET /{id}` (JWT) | assistant seed | 404: 404. Deadline: 504. Other: 503 (AI-CONV-3) |
| Out | reservations | `GET /internal/{id}` (internal token, 10 s) | idle-conversation sweeper retention | Fail closed: the conversation is kept; a 404 releases it (AI-CONV-13) |
| Out | reservations | `GET /{id}` (JWT) | assistant tool device scope | Any failure refuses every device-scoped tool call as an `is_error` result; fail closed (AI-TOOL-11) |
| Out | inventory | `GET /devices/{id}` (JWT) | assistant seed devices | 404: device omitted. Other: 503 (AI-CONV-3) |
| Out | inventory | device, port, template, config-version, config-schema, and schedule routes (JWT) | assistant tools | Becomes an `is_error` tool result; the turn continues (AI-TOOL-2). The schema proxy fails open to the registry (AI-TOOL-7) |
| Out | cabling | `POST /pathfind` (JWT) | `find_path` tool | `is_error` tool result |
| Out | inventory | `POST /devices/batch` (JWT, one per `find_path` call) | `find_path` hop names | Fail open: every hop described in words, the call answers (AI-TOOL-16) |
| Out | execution | `GET /runs?reservation_id` (JWT) | `list_executions_for_reservation` tool | `is_error` tool result |
| Out | inventory | `POST /devices/batch` (JWT, at most one per run list), `GET /drivers/{id}` and `GET /hypervisors/{id}` (JWT, one per distinct id) | the run list's names | Fail open: described in words, the call answers (AI-TOOL-17) |
| Out | cabling | `GET /topologies?id` (JWT, one per conversation) | the assistant seed's topology name | Fail open: described in words, the seed answers (AI-CONV-2) |
| Out | inventory | `GET /templates/{id}` (JWT, 15 s) | a device plan's template, at the draft and again at the confirm | Fail closed: 401 and 403 relayed, else 503; nothing is written (AI-PLAN-4, AI-PLAN-11) |
| Out | inventory | `POST /devices/import?create_only=true` (JWT, 120 s, one per rehearsal with `dry_run=true` and one per confirm, with `template_id` and `template_updated_at`) | a device plan's rehearsal and its one write | Rehearsal: no plan (AI-PLAN-8). Write: judged by `outcome_of`, never sent again (AI-PLAN-13) |
| Out | inventory | `GET /drivers/{id}` (JWT, 15 s) | the driver of a new template, at the plan and again at the confirm | Fail closed: 401 and 403 relayed, else 503; nothing is written (AI-NEW-12) |
| Out | inventory | `POST /import/rehearsal` (JWT, 120 s) | the rehearsal of a new template, with the devices on it | No plan (AI-NEW-13, AI-NEW-21) |
| Out | inventory | `POST /templates/import?create_only=true` (JWT, 120 s, one per confirm) | the one write of a new template | Judged by `outcome_of`, never sent again (AI-NEW-15, AI-NEW-16) |
| Out | inventory | `GET /templates?skip&limit=500` (JWT, 30 s for one search) | the new template read back, and looked for while it is not known | Nothing is made on it, and it is read again when the plan is opened (AI-NEW-15, AI-NEW-16) |
| Out | inventory | `GET /templates/{id}` (JWT, 15 s, one per confirm) | whether a new template was changed after HERD read it back | The plan says that it could not be checked, and its groups are not created (AI-NEW-22, AI-NEW-29) |
| Out | inventory | `GET /device-groups?skip&limit=500` (JWT, 30 s for one search) | whether a new group's name is free, when it is planned, and the group itself while it is not known | No plan (AI-NEW-26); it stays not known until the plan is opened again (AI-NEW-30) |
| Out | inventory | `POST /device-groups` and `POST /device-groups/{id}/devices/bulk` (JWT, 60 s, one each for a group) | the two writes of a new group | Judged by `outcome_of`, never sent again (AI-NEW-29, AI-NEW-30) |
| Out | inventory | `GET /device-groups/{id}` (JWT, within the same 30 s) | the members of a new group that are not known | They stay not known until the plan is opened again (AI-NEW-30) |
| Out | inventory | `GET /devices?template_id&skip&limit=500` (JWT, within the same 30 s) | the devices a plan with rows that are not known created; before its groups, the ids of all it created | Each name is read by itself (AI-PLAN-14); no group is created (AI-NEW-30) |
| Out | inventory | `GET /devices?search&skip&limit=500` (JWT, 30 s for all of one plan's names) | the device of a row that is not known | The row stays not known until the plan is opened again (AI-PLAN-14) |
| Out | allowlisted web host | `GET` (no credentials) | `read_doc` web source | `is_error` tool result (AI-DOCS-10 to AI-DOCS-13) |
| Out | execution | `POST /internal/validate-package` (internal token) | recipe validation | Fail closed: 503, no draft stored (AI-RECIPE-8) |
| Out | cabling, inventory | `GET /topologies/{id}`, `POST /devices/batch`, `GET /templates/{id}` (JWT) | purpose preview signals | Fail open: the signal is left out (AI-PURPOSE-7) |
| Out | inventory, cabling | `GET /devices/{id}/internal`, `GET /templates/{id}/internal`, `GET /devices/{id}/apply-jobs/internal`, `GET /internal/forks/{id}` (internal token) | purpose end-pass signals | Fail open: the signal is left out |

## 11. Configuration

All are ai-orchestrator environment variables unless marked; [ENV_VARS.md](../ENV_VARS.md)
has the full list.

| Setting | Default | Effect |
|---|---|---|
| `AI_PROVIDER` | `anthropic` | `anthropic` or `openai_compat` (AI-PROV-1) |
| `AI_BASE_URL` | empty | Provider endpoint; root for anthropic, with `/v1` for openai_compat |
| `AI_API_KEY` | empty | Provider key; blank sends `EMPTY` |
| `AI_MODEL` | `claude-sonnet-4-6` | Model id; also echoed as `model` in answers and `generated_by` in recipes |
| `AI_MAX_TOKENS` | `4096` | Per-call output cap |
| `AI_TLS_VERIFY` | `true` | Provider TLS verification (AI-PROV-12) |
| `AI_CA_CERT` | empty | CA bundle path; wins over `AI_TLS_VERIFY` |
| `ANTHROPIC_API_KEY` | empty | Never used; triggers a startup warning (AI-PROV-19) |
| `AI_GENERATE_MAX_REPAIRS` | `2` | Generation re-prompts, 0 to 5 |
| `AI_RESOLVER_CANDIDATES_PER_TEMPLATE` | `8` | Resolver candidates per template, 1 to 50 |
| `AI_RESOLVER_MAX_SEARCH_STEPS` | `5000` | Resolver step budget, at least 1 |
| `RESERVATION_START_GRACE_SECONDS` | `300` | Reservations' variable, read here too: a generate window starting within it offers only `AVAILABLE` devices (AI-GEN-18), and one starting earlier than now minus it is refused (AI-GEN-1); at least 0 |
| `RESERVATION_MAX_DURATION_SECONDS` | `2592000` | Reservations' variable, read here too: a longer generate window is refused (AI-GEN-1); 0 disables; at least 0 |
| `RESERVATION_MAX_START_AHEAD_SECONDS` | `31536000` | Reservations' variable, read here too: a generate window starting later than now plus it is refused (AI-GEN-1); 0 disables; at least 0 |
| `AI_DAILY_TOKEN_QUOTA` | `0` | Per-user daily tokens; 0 disables metering |
| `UPLOAD_MAX_FILES` | `5` | Files per generate request |
| `UPLOAD_MAX_FILE_BYTES` | `5242880` | Bytes per file |
| `UPLOAD_MAX_EXTRACTED_CHARS` | `80000` | Extracted characters per request |
| `ASSISTANT_MAX_TOOL_ITERATIONS` | `8` | Tool rounds before the forced final answer |
| `ASSISTANT_TOOL_RESULT_CHAR_CAP` | `8000` | Tool result cut; also sizes `read_doc` windows |
| `ASSISTANT_OVERALL_DEADLINE_S` | `90.0` | Loop deadline per turn |
| `ASSISTANT_PER_CALL_TIMEOUT_S` | `20.0` | Per model call inside the loop |
| `ASSISTANT_CONVERSATION_TTL_HOURS` | `24` | Idle conversation lifetime; must be positive |
| `ASSISTANT_MAX_TURNS` | `40` | Messages kept per conversation, seed counted |
| `ASSISTANT_HISTORY_TOKEN_BUDGET` | `60000` | Estimated tokens kept per conversation |
| `ASSISTANT_SWEEPER_INTERVAL_SECONDS` | `3600` | Sweeper period |
| `AI_WRITE_TOOLS_ENABLED` | `false` | Assistant write tools |
| `AI_DOCS_MANUAL_ENABLED` | `true` | Built-in manual source |
| `AI_DOCS_CORPUS_DIRS` | empty | Operator corpora, `name=/abs/path` comma-separated |
| `AI_DOCS_WEB_ENABLED` | `false` | Web documentation source |
| `AI_DOCS_WEB_ALLOWED_PREFIXES` | empty | https prefixes the web source may fetch |
| `AI_DOCS_WEB_MAX_BYTES` | `524288` | Web body cap |
| `AI_DOCS_INDEX_TTL_SECONDS` | `600` | Corpus index lifetime |
| `AI_RECIPE_AUTHORING_ENABLED` | `false` | Recipe routes |
| `AI_RECIPE_MAX_ATTEMPTS` | `3` | Drafting attempts per request |
| `AI_ADMIN_ASSISTANT_ENABLED` | `false` | Device plan routes and a template's proposal (AI-PLAN-1, AI-NEW-1) |
| `AI_PURPOSE_CLASSIFICATION_ENABLED` | `false` | Purpose routes |
| `AI_PURPOSE_INCLUDE_TRANSCRIPTS` | `true` | Transcripts in the end pass |
| `INTERNAL_API_TOKEN` | empty | Token for validate-package and the internal purpose route |

Fixed in code, not configurable: the status probe cache (30 s); the inventory and seed HTTP
timeouts (15 s); the seed gather deadline (30 s); the pathfind chunk (200) and timeout
(20 s); the commit HTTP timeout (15 s); the validate-package timeout (120 s); a device plan's import timeout (120 s), its devices (50 from a text, 500 from a table of at most 60 columns and 1 MiB), the 5 rows of it the assistant sees, the 30 seconds an opening looks for devices, and the 24 hours an unconfirmed one is kept; a proposed template's 10 sections and 60 fields; the 30 seconds a new template is looked for; the
classifier retry (one) and rationale cap (500); the transcript budget (200 rows, 12000
characters); the search hit cap (10); the corpus file cap (2 MiB); the redirect cap (3);
the upload read chunk (64 KiB); a generate window's device scan per template (500) and
availability chunk (200) and timeout (15 s).

## 12. Test coverage map

| Level | Where | Notes |
|---|---|---|
| Unit | `services/ai-orchestrator/tests/` (providers, client, resolver, generator, extractor, committer helpers, tools, docs, recipes, device plans, purpose, usage, conversation repo, all with stub providers and mocked HTTP); `tests/unit/test_ai_eval_scoring.py`, `tests/unit/test_template_proposal_parity.py`, `tests/unit/test_planned_template_parity.py`, `tests/unit/test_compose_settings_wiring.py`, `tests/unit/test_no_yield_inside_cancel_scope.py`, `tests/unit/test_ai_no_wait_in_a_transaction.py`; frontend `frontend/src/test/components/AIDialog.test.tsx`, `AICommitDialog.test.tsx`, `AIAssistantTab.test.tsx`, `AIApplyConfirmModal.test.tsx`, `RecipeDraftPanel.test.tsx`, `frontend/src/test/pages/CreateWithAIPage.test.tsx`, `CreateWithAIPageTable.test.tsx`, `CreateWithAIPageTableShown.test.tsx`, `CreateWithAIPageTruth.test.tsx`, `frontend/src/test/lib/devicePlans.test.ts`, `frontend/src/test/lib/errors.test.ts`, `frontend/src/test/hooks/usePurposeSuggestion.test.tsx` | No unit test calls a real provider |
| Functional (through the service API) | the route tests in `services/ai-orchestrator/tests/` (`test_device_plan_routes.py`, `test_device_plan_table_routes.py`, `test_device_plan_proposal_routes.py`, `test_device_plan_template_routes.py`, `test_generate.py`, `test_commit.py`, `test_reservation_assistant.py`, `test_reservation_assistant_coverage.py`, `test_reservation_assistant_stream_deadline.py`, `test_assistant_turn_ends_once.py`, `test_assistant_deep_tool_input_route.py`, `test_assistant_loop_ending_tool_call_route.py`, `test_assistant_run_names_route.py`, `test_assistant_unreadable_answers_route.py`, `test_recipes_routes.py`, `test_purpose_classification_routes.py`, `test_purpose_refusal_reasons.py`, `test_template_identity_route.py`, `test_quota_route.py`, `test_usage_route.py`, `test_status.py`) via httpx against the app | Upstream services are mocked with respx or dependency overrides |
| Integration (running stack) | `tests/integration/test_admin_assistant_devices.py`, `test_admin_assistant_tables.py`, `test_admin_assistant_templates.py`, `test_ai_status.py`, `test_ai_provider_wiring.py`, `test_ai_commit_route.py`, `test_ai_commit_outcomes_live.py`, `test_ai_assistant_multi_turn.py`, `test_ai_assistant_tools.py`, `test_ai_assistant_path_names.py`, `test_ai_assistant_run_names.py`, `test_ai_generate_uploads.py`, `test_ai_generate_window.py`, `test_template_identity.py`, `test_recipe_authoring_gate.py`, `test_execution_configure_gate.py`, `test_purpose_review_flow.py` | The gates, CI's integration job, and the nightly run the stack on the scripted AI mock (issue #1408; `docker-compose.ai-mock.yml`, `infra/ai-mock/ai_mock.py`, docs/specs/TESTING.md): every AI path runs there against fixed answers, and the tests named `*_on_the_mock` and the upload tests assert those answers exactly; the unconfigured 503 tests skip there. The tests that judge a real model's own tool-call choices carry `@pytest.mark.ai_model`, skip on the mock, and run only in the opt-in `make test-integration-ai` against a stack whose `.env` names a real provider; no gate runs them (`tests/unit/test_ai_model_marker_wiring.py`, `tests/unit/test_ai_mock_wiring.py`) |
| Stress and load | `tests/load/locustfile.py` (`DevicePlanner`, `make test-load-device-plans`, and `AssistantCrowd`, `make test-load-assistant-turns`, both in no gate) | Thirty slow device drafts at once beside a quota read, a confirmed plan of 50 devices, and one of 500 from a table, beside device lists, the list of 100 plans of 500 (AI-PLAN-10, AI-PLAN-14), and a new template of 60 fields planned and confirmed, alone (AI-NEW-15) and with 50 and with 500 devices on it (AI-NEW-22); thirty slow assistant turns at once beside a quota read (AI-POOL-1). No other AI route is called and no archive uploaded. `find_path`'s hop names cost one inventory batch read per call, whatever the hop count, pinned at unit level (`test_a_path_with_many_hops_is_named_in_one_read_of_at_most_the_batch_cap`, AI-TOOL-16); a run list costs one such read and one driver read per distinct driver, at most 8 at once (`test_the_name_reads_are_few_and_carry_the_callers_own_token`, `test_many_distinct_drivers_are_read_once_each_and_a_few_at_a_time`, AI-TOOL-17), and a conversation's seed one topology read. A windowed generation's upstream calls are bounded instead, at unit level: one inventory read and at most three availability requests per template (`test_fifty_templates_of_300_devices_make_at_most_100_availability_calls`, AI-GEN-18). The PDF and tgz readers' concurrency caps (AI-UPLOAD-22) are exercised at unit level only (`test_at_most_the_cap_of_children_run_at_once`, `test_at_most_the_cap_of_tgz_children_run_at_once`); a locust scenario of concurrent uploads against the mock (issue #1408's optional item) was left out |
| Browser end-to-end | `tests/e2e/test_create_with_ai_playwright.py`, `test_ai_feature_gate.py`, `test_ai_generate_dialog.py`, `test_ai_generate_window_playwright.py`, `test_ai_commit_outcome_playwright.py`, `test_recipe_panel_gate.py`, `test_purpose_classify_playwright.py`, `test_tier2_playwright.py` (`test_assistant_stream_token_by_token`), `test_ai_chat_multi_turn.py` | On the AI mock stack all of them run (each skips only on a stack with no AI provider): the classify test asserts the mock's category exactly, and the chat and stream tests assert the mock's `DEFAULT_ANSWER` in each assistant bubble. `tests/e2e/test_device_config_apply_playwright.py` also opens the tab, with both assistant routes answered in the page |
| Measurement | `tests/ai_eval/` (`make ai-eval`) | Opt-in, in no gate (AI-EVAL-1) |

The service's provider classes and AIClient are also driven against the mock module itself,
over real HTTP with each provider's SDK and no stack, by
`services/ai-orchestrator/tests/test_ai_mock_round_trip.py`.

The upload readers (AI-UPLOAD-1 to AI-UPLOAD-28) were reached only by the unit tests and the
in-process route tests until issue #1408: the stacks that decided a result configured no AI
provider, so `/generate` answered 503 there before it read an upload (AI-GEN-2). On the AI
mock stack `tests/integration/test_ai_generate_uploads.py` sends an honest PDF, an honest
tgz, a hostile PDF, a tgz past the entry ceiling, a tgz past each other kind of code
ceiling and one that is not gzip (each read in the tgz child in the image since issue
#1409), an honest tar.gz after them, a tgz whose member of four-byte characters is cut at
the character budget (issue #1648), a file at and one byte past the per-file cap, and
one file past the count cap through the gateway to the built image. The aggregate
cap (AI-UPLOAD-2) cannot be passed through the route without first passing the count or
the per-file cap, so it stays a unit-level rule.

Not run for this document: nothing was run against a running stack or a real provider. The
integration, browser, and evaluation suites were read, not run. `test_vllm_live.py` under
`services/ai-orchestrator/tests/integration/` needs a live vLLM and was not run.

## 13. Known limits and gaps

### Open defects

- Issue #2221: the anthropic provider reports the endpoint's own stop reason, so a reply
  that holds a tool call under `end_turn` is reported as `end_turn`, where the
  OpenAI-compatible provider answers `tool_use` (AI-PROV-14).
- Issue #2244: after Restore, Reload, or Clear canvas has taken an AI proposal off the
  canvas, its proposal bar stays (AI-UI-5).
- Issue #2339: the end pass's config-apply signal counts every job of each device, not
  only the jobs of the reservation being classified (AI-PURPOSE-6).
- Issue #2347: the commit dialog's Purpose field has no length limit, and the server
  refuses a purpose over 500 characters (AI-UI-6).
- Issue #2404, its third part: the commit dialog writes `1 devices` and `1 edges`
  (AI-UI-6).
- Issue #2491: the generate dialog says that AI is not configured for a 503 with no usable
  detail, whatever sent it (AI-UI-2).
- Issue #2554: an AI commit books its new topology without naming the revision it wrote,
  so a write of that topology made in between is not refused (AI-COMMIT-11).
- Issue #2558: the chat learns a new conversation's id only from the `done` frame, so a
  person who leaves during the first answer starts a new conversation with the next
  question (AI-UI-10).
- Issue #2562: a configuration push whose run ended `TIMEOUT` is reported `failed`, though
  the device may have been configured (AI-COMMIT-17).
- Issue #2595: when the assistant's stream breaks, the chat says `Failed to ask the
  assistant`, though a write tool of that turn may have acted (AI-UI-20).
- Issue #2636: Create with AI renews a sign-in that ends within a fixed 735 seconds, whatever
  `AI_STRUCTURED_DEADLINE_S` is set to, so where that setting is raised a slow draft can
  spend its tokens and make no plan (AI-PLAN-19).

(#1039 is resolved by AI-CONV-13; #1202 by AI-UPLOAD-19 to
AI-UPLOAD-25; #1279 by AI-UPLOAD-8; #1280 by AI-TURN-9; #1409 by AI-UPLOAD-26 to
AI-UPLOAD-28; #1648 by AI-UPLOAD-9 and AI-UPLOAD-18; #1741 by AI-UPLOAD-29; #2470 by AI-TURN-3;
#2557 by AI-POOL-1 and AI-CONV-14; #2559 by AI-TURN-13.)

### Limits by decision

- After ai-orchestrator is killed in the middle of an assistant's answer, the next question
  of that conversation is refused as busy until the service has started again, which ends
  the hold of the lost turn, or until the hold ends by itself, at most 135 seconds after its
  question by default (AI-CONV-14). With several processes, a start of one ends the holds of
  the others' running turns too: a question sent then is answered, and the earlier turn,
  which can no longer be stored, is told as failed. An ordinary stop ends its turns and
  their holds (AI-TURN-12).
- The assistant never names a person other than the asker in a run (AI-TOOL-17, issue
  #2178): a run another user started or retried says `another user` or `an administrator`,
  for an admin asker too. The project lead decided this for now and the owner may reverse
  it: naming anyone else would take a read of that person by id that ai-orchestrator does
  not make today, and names are kept narrow. Surfaces that show a person's name under
  their own rules, such as the calendar's `owner_name`, are unchanged. The ids it still
  hands the model with neither a name nor words are of things that have no name: the
  reservation's own `id`, a run's `id`, and the ids of a configuration version, a
  scheduled job, and a dynamic request; and the ids inside a run's `input_params`, which
  repeat the row's own device (with `HERD_device_name` beside it), user, and reservation.
  The base system prompt tells the model not to write an id in a reply unless the person
  asks for that id (AI-TOOL-16).
- A duplicate device-to-device edge in a proposal is refused although the canvas supports
  parallel cables (AI-GEN-12): issue #827 and the comment in `_validate_against_inventory`.
- An infeasible proposal fails with 422 rather than being returned flagged or with an edge
  dropped (AI-RESOLVE-14): the `TopologyUnconnectableError` docstring and issue #828.
- The resolver judges reachability only and leaves port choice to cabling's fork-save
  resolver (AI-RESOLVE-11): the module docstring of
  `services/ai-orchestrator/app/services/resolver.py`, ADR 0006, issue #531.
- The web fetch's address check and its connection resolve the host name separately, the
  DNS rebinding window (AI-DOCS-11). Recorded as a known limitation in ADR 0015 (decision
  3) and [AI_ASSISTANT.md](../AI_ASSISTANT.md); the web source ships disabled and behind an
  operator allowlist.
- A terminal reservation whose classification hit the attempt cap is no longer pending,
  so its idle conversations are deleted after the TTL (AI-CONV-13, issue #1067); a later
  Classify now on that row runs without the transcript. Recorded in
  [AI_PURPOSE_CLASSIFICATION.md](../AI_PURPOSE_CLASSIFICATION.md).
- The ceilings on an uploaded tgz are fixed constants, not settings, and passing one
  refuses the file instead of keeping the text extracted so far (AI-UPLOAD-11,
  AI-UPLOAD-12, AI-UPLOAD-15): issues #1195 and #1201 and the comments on
  `MAX_TGZ_ENTRIES` and `MAX_TGZ_MEMBER_HEADER_BYTES` in
  `services/ai-orchestrator/app/services/extractor.py`. A support bundle of more than
  10,000 members, one the reader must pass 100 MiB of, one with more than 64 KiB of
  extended headers in front of a member or 4 KiB of pax global headers, or one holding a
  sparse member (AI-UPLOAD-16, for example a `tar --sparse` archive of a file with holes)
  is refused.
- The credential mask of AI-TOOL-12 is CFG-EXEC-8's heuristic (`device-configuration.md`,
  section 13, states the same list, and the `config_redaction.py` module docstring).
  Not masked: a secret under a key none of whose parts is a keyword and that the log
  pattern does not match (`pw`, `pass`, `otp`, `pin`, `privkey`, `keystring`, `hash`); a
  secret with no keyword before it in its line or JSON-escaped line, including one on the
  next line or in the next list item after a keyword (`password` then `S3cret`: masking
  the next item would also cut the command after every `no password`), and a value after
  a separator the rule does not know (`password|S3cret`, `-p S3cret`); a keyword glued to
  its value (`passwordS3cret`, a mistyped device echo), split (`pass word`), abbreviated
  (`pw=`), joined (`apikey=`), or written with zero-width or fullwidth characters; encoded
  text (base64); a URL password over 1024 characters, or behind a user name over 256 or
  a scheme over 32; the part of a secret after a literal two-character `\n` inside it;
  the text of an XML element after its first child element, of an element with a
  namespace prefix (`<ns:password>`), or inside CDATA; a tuple repr (`('password', 'x')`);
  and a secret written as a
  key name itself. `ao` (a TCP-AO option, which names a key chain), `priv` (SNMPv3's
  privacy password, always after `auth`), and `pass` and `pw` (plain words in firewall
  and pseudowire configuration) are not keywords on purpose. Such a value reaches the provider. Issue #1464 checked every in-repo
  driver's configuration fields and widened the mask for the FRR, IOS, EOS, PAN-OS
  (CLI and XML), NETCONF, and SR Linux forms its reviews found.
- Masking cost is linear in the text's length
  (`services/common/tests/test_config_redaction_cost.py` pins it with relative timings,
  issue #1464). It runs synchronously on the event loop: execution masks a `POST /execute`
  call's `method_kwargs`, whose request body has no size cap, and the assistant masks run
  outputs (up to 100 rows, each unbounded) before the 8000-character cap. Pinned to one
  core on the development host, 16 MB costs 0.1 s to 4.8 s depending on its shape (a run of `a-` after a `://` is the slowest measured). It is
  not offloaded to a thread: execution's default pool is shared with driver runs, so
  masking would queue behind them; a request body cap is the bound to add (CFG-EXEC-8,
  AI-TOOL-12).
- What the other AI surfaces send to the provider, as reviewed for issue #1464. Not
  masked because not a stored configuration or credential by design: `get_device` and
  `get_device_ports` send every `field_data` value except the ones AI-TOOL-4 drops, so a
  credential in a field the template types as something other than `password` is sent;
  `get_device_config_schema` sends the driver's published schema or the registry's
  (driver-authored text); `find_path` sends cabling's path (device and port names);
  `propose_config_change` echoes only the new version's id and number, or the words of
  inventory's 422 refusal, which quote no configuration value (CFG-SCHEMA-13, AI-WRITE-6); `schedule_config_apply`
  echoes the job's id, mode, time, and status; the documentation tools send
  operator-approved pages; the seed sends reservation, topology, and device names, statuses, and
  the purpose text (AI-CONV-2). Generation sends template names, vendors, models, and
  counts, the user's prompt, and the files the user attaches, which are sent as read
  (a configuration file attached by the user is the user's choice); the committer calls
  no provider; recipe drafting sends the admin's prompt, feedback, and the current draft;
  purpose classification sends names, wiring shape, apply job names (config version
  descriptions, free text), and user and assistant text, never tool results (AI-PURPOSE-6,
  AI-PURPOSE-9).
- A tool result stored before issue #1464 keeps the unmasked configuration in
  `assistant_messages.content_blocks` until the conversation is swept (AI-CONV-9,
  AI-CONV-13); the upgrade rewrites no row, and AI-TOOL-13 masks it whenever it is
  resent. An assistant turn written before issue #1464 that quoted a credential is
  resent as written on every later turn of its conversation and through purpose
  classification's transcripts (AI-PURPOSE-9) until the sweep (24 hours idle by
  default, longer under the purpose-classification exemption of AI-CONV-13):
  [OPERATIONS.md](../OPERATIONS.md), "Upgrade path".
- `GET /status` is unauthenticated and its construction probe is cached for 30 seconds
  (AI-PROV-5, AI-PROV-7): issue #606 and the docstring of `_ProviderConstructionCache`.
- Usage rows are written only when a quota is configured (AI-QUOTA-1): the comment on
  `ai_daily_token_quota` in `services/ai-orchestrator/app/config.py` and
  [ENV_VARS.md](../ENV_VARS.md).
- The end-of-reservation pass resends assistant transcripts to the same provider unless
  `AI_PURPOSE_INCLUDE_TRANSCRIPTS` is off (AI-PURPOSE-6): ADR 0013 point 11.
- Write tools, recipe authoring, purpose classification, and web documentation are off by
  default and refused at the route or dispatch boundary when off (AI-WRITE-1, AI-RECIPE-1,
  AI-PURPOSE-1, AI-DOCS-9): issue #113's discipline, recorded in the comments in
  `services/ai-orchestrator/app/config.py`.
- The multi-turn chat is the only assistant UI, for every operator, and a reopened
  reservation dialog shows an empty thread on the kept conversation id: there is no
  route that returns a conversation's history (AI-UI-9, AI-UI-10). The owner decision
  on issue #1338, which deleted the single-shot form and its build flag rather than keep
  the form under an honest name.

Where the AI guides, docstrings, or UI text disagree with the code, the rules above
describe the code; issue #1041 corrected every disagreement found when this document was
written.
- Context-file tgz extraction has no code ceiling on CPU time other than the
  decompressed-stream ceiling: an upload of 250 to 356 KB whose members each sit behind
  64 KiB of minimal pax records would cost 20 to 27 s of walk, because an archive-wide
  pax-record cap would refuse honest PAX archives (GNU tar writes an `x` header per
  member). Owner decision recorded in the #1205 review. Since #1409 the walk runs in the
  capped child, so such an upload costs the child, not the service, and ends at
  `TGZ_CPU_SECONDS` with the CPU refusal (AI-UPLOAD-26, AI-UPLOAD-27), charged against the
  quota (AI-UPLOAD-25).
- The tgz kernel ceilings are fixed constants, not settings (AI-UPLOAD-26): an honest
  archive whose walk needs more than 192 MiB of address space or 5 CPU seconds is
  refused. The largest honest walk measured needed 106 MiB (ten million four-byte
  characters across nine members, the character budget raised to 10 million) and the
  slowest 0.51 CPU seconds; raising `UPLOAD_MAX_FILE_BYTES` or `UPLOAD_MAX_EXTRACTED_CHARS` far past their
  defaults moves honest walks toward those limits.
- The PDF ceilings are fixed constants, not settings (AI-UPLOAD-19, AI-UPLOAD-22): an
  honest PDF that needs more than 512 MiB of address space or 20 CPU seconds is refused.
  The slowest of the 60 real PDFs measured (6.9 MB of scanned pages, over the upload cap,
  with no text) took 48 CPU seconds; an image-only PDF yields no text anyway. Raising
  `UPLOAD_MAX_EXTRACTED_CHARS` makes honest reads walk further and take longer.
- The JSON parse runs in the service process (AI-UPLOAD-22, AI-UPLOAD-24): a 5 MiB
  upload of empty nested arrays parses to about 32 times its size in Python objects. It
  is bounded by the upload cap and the `file` pool's concurrency cap, not by a kernel
  limit; moving it into a capped child, as the tgz walk was (#1409), would bound it the
  same way as a PDF.

- What an administrator pastes into a device plan's box is masked by a heuristic, not by a
  guarantee (AI-PLAN-5): a password with no keyword before it on its line, as in a column of
  a table separated by commas or tabs, reaches the model, and could come back in a value,
  which is stored and which every admin reads once the plan is confirmed, or in the
  explanation, which is stored until then. A value under a password field's key never does.
- Two plans of one person that create the same template, each with its answer lost, both say
  `created` once one of them is stored: nothing in inventory tells them apart, and the template is
  the one that was reviewed either way (AI-NEW-16).
- Where HERD did not learn that a template was created (the answer was lost, HERD stopped before it
  stored the answer, or inventory reported a failure of its database), and somebody renamed or
  deleted it before HERD found it, the rest of that plan, planned again, creates it once more under
  the free name (AI-NEW-24).
- A template that somebody changes while the devices of a plan are written ends the plan in part:
  the devices before the change are created, the rest are refused and have to be planned again
  (AI-PLAN-11, ADR 0020). A change after the last device is an ordinary change of a template that
  has devices; only a plan that created the template says so (AI-NEW-22).
- A device group that the confirming person makes by hand under a planned name, after the mark of its
  step, counts as the plan's when the answer of the create was lost, and gets the plan's devices
  when it is as a create leaves it, with the planned description (AI-NEW-27). Between the create of
  a group and the request that puts the devices in it, somebody can give a user group access to it;
  its people then see the devices. Neither touches anything that was there before the confirm.
- The same holds for a device. One that the confirming person makes on the plan's template under the
  name of a row, by hand or with another plan, after the mark of the devices' step counts as the
  plan's when the answer of the import was lost, or when the one the import created is deleted or
  renamed before HERD reads the ids. It is then put in the row's group and leaves `No Pool`, and the
  people who saw it by their access to `No Pool` do not see it that way any more (AI-NEW-27,
  AI-PLAN-14).
- A group whose create had no answer, and that HERD found only when the plan was opened again, stays
  empty: a later opening sends nothing (AI-NEW-31). A device that somebody deletes before its group
  is filled makes inventory refuse the whole request for that group (INV-GRP-7), and the others are
  put in it by hand.
- Where no group is named `No Pool`, since it was renamed or deleted, a plan can create one of that
  name, as an admin can by hand; every device created later joins it (INV-DEV-4).
- In a proposed template the protection of a secret is the person's answer, not HERD's or the
  model's (AI-NEW-5): a field the model calls "Site code" for what the text calls a password has
  an open question and no mark that says so. A password pasted without a keyword before it can
  come back in any text of the proposal, which is answered to the person who pasted it and
  kept nowhere.
- A key the model gave twice in one object of its answer is seen only with an OpenAI-compatible
  provider, which hands the input of a call over as the text the model wrote. The Anthropic SDK
  hands it over as an object, and of two values of one key HERD gets the last and cannot know
  of the other (AI-PLAN-6, AI-TABLE-7, AI-NEW-3). Neither value can be more than the tool has a
  place for.
- A person can name the wrong line as the header line. The cells of that line then go to the
  model as headers, unless the person maps the columns, and stay in the plan, a password in it
  included when it is a device's. `table/columns` shows them those cells, with its warnings,
  before they name it; HERD cannot tell whether they looked, nor whether a program sent the
  number without asking. Where the line is a title, the real header line becomes a row the
  person sees in the plan.
- A value can stand in the wrong field of a stored row with no mark, a password too. A line
  with one separator too many inside a value and one cell left out has the usual count of
  cells. So has a line with one of the two alone, where the lines do not all end in the same
  number of separators, or where as many lines have the header's count as have another. A
  column of passwords under a header neither HERD nor the person holds back can be mapped to a
  plain field like any other. In a line with fewer cells than the header a cell left out in the
  middle moves the ones after it into the field before; that row is marked (`short_line`).
- A quotation mark left open in a line of devices, and closed by a mark further down that stands
  at the end of a cell, makes one row of the lines between, as in any CSV file. The cells of the
  devices under the first, passwords too, are then part of one value of the first, and those
  devices have no row. The row is marked with its last line (`last_line`), as one whose value
  holds an honest line break is: HERD cannot tell the two apart.
- Nothing in an import's report says that inventory honored `create_only`: one that ignored
  it is seen only when a name was taken, by an `update` in the report (AI-PLAN-17).
- A template changed between a confirm's read of it and the import is not seen
  (AI-PLAN-11), and a device the same person made by hand under a planned name, after the
  confirm, counts as the plan's when the import's answer was lost (AI-PLAN-14).
- Inventory may still be writing the rows of an import after the 120 seconds in which HERD
  waits for its answer. They read as not known then, and a later reading finds them
  (AI-PLAN-14).
- The two clocks of AI-NEW-9 are assumed to run at one speed. When the database's clock is set
  forward, or the process stands still between its last look at its clock and the send, a
  reader can close the plan before the import of a step that is marked leaves. Its rows read
  as not known then too, never as not tried, and no later step is sent.
- The page cannot tell that a value was given to the wrong device: a value that stands
  as a word anywhere in the text carries no mark (AI-PLAN-7), and the page says above the
  list that a value without the mark can belong to another device (AI-PLAN-20).
- No evaluation suite scores how well a real model fills a plan or maps the columns of a
  table (issue #2633); the tests marked `ai_model` in
  `tests/integration/test_admin_assistant_devices.py` ask one for a plan, outside every gate.

### Rules with no test

None at this commit: issue #1040 added the tests for the rules this section listed.
