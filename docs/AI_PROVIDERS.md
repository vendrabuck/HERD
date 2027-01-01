# Configuring HERD's AI provider

HERD's AI features (`/api/ai/generate`, `/api/ai/templates/suggest-identity`, `/api/ai/reservations/{id}/assistant`, recipe drafting, the assistant for administrators (`/api/ai/admin/plans`), and purpose classification) are powered by a pluggable LLM provider. You select the backend with `AI_PROVIDER` and HERD adapts: `anthropic` calls the Anthropic API; `openai_compat` calls any OpenAI-compatible chat-completions endpoint, including vLLM, Ollama, LM Studio, OpenAI proper, and Azure OpenAI.

This document covers the operational steps to switch providers on a running deployment. For the env-var reference, see [ENV_VARS.md](ENV_VARS.md). For the user-facing flows, see [AI_GENERATE.md](AI_GENERATE.md) and [AI_ASSISTANT.md](AI_ASSISTANT.md).

## What changes when you switch

Only two services consume the AI environment variables: `ai-orchestrator` (the service that calls the LLM) and `config` (the service that surfaces these settings in the in-app config editor). Other services do not care about the provider. That means switching requires recreating those two containers, not the whole stack.

A setting saved on the HERD Configuration page (`/config`) outranks `.env`. If anyone has saved that page, change the AI settings there instead of in `.env`; the steps below edit `.env` and work only while the page has never been saved. [ENV_VARS.md](ENV_VARS.md) has the exact order.

## Before you switch

- Confirm the destination provider works in isolation. If you are pointing at a local LLM via `openai_compat`, the endpoint should answer `GET /v1/models` with a JSON list. For a keyless local `anthropic` endpoint, `AI_BASE_URL` is the server root and it should serve `POST /v1/messages` in Anthropic format. For hosted Anthropic, the key should be valid.
- If you are pointing at a self-signed local LLM, set `AI_TLS_VERIFY=false`. Without it, the AsyncOpenAI SDK will refuse the connection at TLS handshake.
- If you are using tool-use (which `/generate` and the reservation assistant both require), confirm the local server is launched with tool-call parsing enabled. For vLLM that is `--enable-auto-tool-choice` plus a `--tool-call-parser` flag appropriate for the model family. Without it the loop exits early with raw text instead of structured tool calls.

## Step-by-step: switch to a local OpenAI-compatible endpoint

1. Edit `.env`:

   ```env
   AI_PROVIDER=openai_compat
   AI_BASE_URL=https://your-llm-host:8000/v1
   AI_API_KEY=any-non-empty-placeholder-or-real-key
   AI_MODEL=your-model-identifier
   AI_TLS_VERIFY=false
   ```

   `AI_API_KEY` may be left blank for a local server that ignores auth: the AsyncOpenAI SDK rejects a blank key, so HERD substitutes the literal `EMPTY` when it is blank for the `openai_compat` provider. `AI_MODEL` is the exact identifier the local server expects: for vLLM that is the HuggingFace path or the alias you launched the server with; for Ollama that is the model tag.

2. Recreate the two services that read the AI variables:

   ```bash
   docker compose up -d --force-recreate ai-orchestrator config
   ```

   `docker compose restart` does NOT re-read `.env`; you must `up -d --force-recreate` for the env change to take effect.

3. Verify the orchestrator reports the new provider:

   ```bash
   curl -sk https://localhost/api/ai/status
   ```

   Expected:

   ```json
   {"enabled": true, "provider": "openai_compat", "model": "your-model-identifier", "recipe_authoring": false, "admin_assistant": false, "degraded": false, "reason": null, "purpose_classification": false, "generation_window": {"start_grace_seconds": 300, "max_start_ahead_seconds": 31536000, "max_duration_seconds": 2592000}}
   ```

   `generation_window` repeats the reservation window bounds the generate dialog checks, so its numbers follow your `RESERVATION_*` settings.

4. Make a real call to confirm end-to-end wiring. The cheapest one is `suggest-identity`; it is a single round trip and exercises tool-use:

   ```bash
   TOKEN=$(curl -sk -X POST https://localhost/api/auth/login \
     -H "Content-Type: application/json" \
     -d '{"email":"<admin>","password":"<password>"}' | jq -r .access_token)

   curl -sk -X POST https://localhost/api/ai/templates/suggest-identity \
     -H "Authorization: Bearer $TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"name":"FW-400 Firewall"}'
   ```

   A clean response looks like `{"vendor":"...","model":"...","confidence":"high","reasoning":"..."}`. The route needs an admin account. A 503 with the detail `AI orchestrator is not configured` means that HERD sees no usable provider settings: re-check `AI_PROVIDER` and `AI_BASE_URL` on the running container with `docker compose exec ai-orchestrator env | grep AI_`. A 503 with `AI provider is unreachable` means that the settings are there and the endpoint did not answer. A 503 with `This part of HERD is not answering right now. Try again in a moment.` means that the ai-orchestrator container is not up or not healthy yet, or that the path is misspelled.

## Step-by-step: switch to the Anthropic API

1. Edit `.env`:

   ```env
   AI_PROVIDER=anthropic
   AI_BASE_URL=
   AI_API_KEY=sk-ant-...
   AI_MODEL=claude-sonnet-4-6
   AI_TLS_VERIFY=true
   ```

   `AI_BASE_URL` is honored under the `anthropic` provider: when set, the SDK targets that URL instead of the hosted API (this is the keyless local-endpoint mode), and a non-empty `AI_BASE_URL` alone keeps AI enabled even with a blank key. Clear it when switching to the hosted API. `AI_TLS_VERIFY=true` is the default; explicit is fine.

2. Same recreate command:

   ```bash
   docker compose up -d --force-recreate ai-orchestrator config
   ```

3. Same status check:

   ```bash
   curl -sk https://localhost/api/ai/status
   ```

   Expected:

   ```json
   {"enabled": true, "provider": "anthropic", "model": "claude-sonnet-4-6", "recipe_authoring": false, "admin_assistant": false, "degraded": false, "reason": null, "purpose_classification": false, "generation_window": {"start_grace_seconds": 300, "max_start_ahead_seconds": 31536000, "max_duration_seconds": 2592000}}
   ```

4. Same smoke call (`suggest-identity`).

## Disabling AI entirely

To disable AI without removing the configuration, blank the credential for the active provider:

- Under `anthropic`: set both `AI_API_KEY=` and `AI_BASE_URL=` (empty); either one alone keeps the provider configured and AI enabled.
- Under `openai_compat`: set `AI_BASE_URL=` (empty).

Recreate `ai-orchestrator` and `config`. `GET /api/ai/status` will then return `{"enabled": false, "provider": "...", "model": "...", "recipe_authoring": ..., "admin_assistant": ..., "degraded": false, "reason": null, "purpose_classification": false, "generation_window": {...}}`, the frontend will show the **Use AI** button disabled, with the reason on hover and as its accessible description, and hide the **AI Assistant** tab, the template editor's **Suggest with AI** button, and the **Draft with AI** button, and the guarded endpoints will return 503. A browser page that is already open can go on showing the old state; reload it.

## Choosing a model

The provider you pick determines the model identifier format, but the choice of model size matters across all providers:

- **Topology generation (`/api/ai/generate`)**: a single tool-use turn against the inventory (at least one more request on a Claude model that refuses a forced tool choice, see [Anthropic](#anthropic)). Mid-size models in the 14B-class can serve this well.
- **Template identity (`/api/ai/templates/suggest-identity`)**: a single tool-use turn, narrow output. Small models in the 7B-class can serve this.
- **Reservation assistant (`/api/ai/reservations/{id}/assistant`)**: multi-turn tool-use loop, the hardest surface. Realistic floor is the 30B+ class (Qwen 3 family, Llama 3.3 70B, etc.). Smaller models tend to get confused after two or three tool calls.

For local deployments you can configure two HERD instances pointing at two different model sizes, or accept that the assistant tab will degrade gracefully when the model is too small.

## Time limits for a slow local server

A local server that writes few tokens a second can hit HERD's own time limits before it finishes an honest answer. Two settings bound the structured calls (topology generation, template identity suggestions, recipe drafting, device plans, the mapping of a table's columns, the proposal of a device template, purpose classification): `AI_STRUCTURED_CALL_TIMEOUT_S` (default 300) for one model request, and `AI_STRUCTURED_DEADLINE_S` (default 600) for all the requests of one API request together. The defaults assume about 30 output tokens a second, which was not measured on any particular server. A request that writes N tokens at S tokens a second takes about N / S seconds; if that is over 300, raise both settings together, because each request is given the smaller of the per-request value and the time left. `AI_COMMIT_CONFIG_DEADLINE_S` (default 300) separately bounds an AI commit's device configuration pushes. The arithmetic is in [ENV_VARS.md](ENV_VARS.md).

## Common backends and example settings

### vLLM

```env
AI_PROVIDER=openai_compat
AI_BASE_URL=http://vllm:8000/v1
AI_API_KEY=EMPTY
AI_MODEL=Qwen/Qwen3-35B-Instruct
AI_TLS_VERIFY=true
```

Launch vLLM with `--enable-auto-tool-choice --tool-call-parser <parser>` where `<parser>` matches the model family (Hermes-style works for Qwen3; some releases ship a model-specific parser). The base URL must include `/v1`.

If your vLLM serves HTTPS with a self-signed cert (common on bench deployments), set `AI_TLS_VERIFY=false`.

vLLM quirk: vLLM can return `finish_reason="stop"` for a reply that holds tool calls; it was seen on vLLM 0.35.0 for a named tool choice. HERD reads such a reply as a tool call (`stop_reason="tool_use"`, issue #1983), so the calls run and no vLLM setting is needed for it. A reply cut at the token cap (`finish_reason="length"`) stays cut: the assistant does not run the calls it holds. If AI features behave as though tools never ran, check that vLLM was started with the two flags above and that the reply carries `tool_calls`, not the call written as text.

### Ollama

```env
AI_PROVIDER=openai_compat
AI_BASE_URL=http://ollama:11434/v1
AI_API_KEY=EMPTY
AI_MODEL=qwen2.5:32b
AI_TLS_VERIFY=true
```

Ollama added an OpenAI-compatible surface in 0.1.30. Plain HTTP by default; `AI_TLS_VERIFY` only matters if you front it with a self-signed proxy.

### LM Studio

```env
AI_PROVIDER=openai_compat
AI_BASE_URL=http://lm-studio:1234/v1
AI_API_KEY=EMPTY
AI_MODEL=lmstudio-community/Qwen2.5-32B-Instruct-GGUF
AI_TLS_VERIFY=true
```

LM Studio's OpenAI surface is on by default in the **Local Server** tab.

### OpenAI proper

```env
AI_PROVIDER=openai_compat
AI_BASE_URL=https://api.openai.com/v1
AI_API_KEY=sk-...
AI_MODEL=gpt-4o-mini
AI_TLS_VERIFY=true
```

`AI_BASE_URL` must be set explicitly: HERD treats `openai_compat` as unconfigured when it is blank (`/api/ai/status` reports `enabled: false` and the gated endpoints return 503), so the SDK's default URL is never reached.

### Azure OpenAI

Azure uses a non-standard URL shape (deployment-specific). Set `AI_BASE_URL` to the full path including the deployment, e.g. `https://<resource>.openai.azure.com/openai/deployments/<deployment>`. The Azure auth header is also non-standard (`api-key:`), which is currently NOT supported by HERD's OpenAICompatProvider. Azure will land properly when a dedicated provider class is added; for now it is best-effort.

### Anthropic

```env
AI_PROVIDER=anthropic
AI_BASE_URL=
AI_API_KEY=sk-ant-...
AI_MODEL=claude-sonnet-4-6
AI_TLS_VERIFY=true
```

`AI_TLS_VERIFY` (and `AI_CA_CERT`) are honored by both providers whenever `AI_BASE_URL` is set: each builds its HTTP client with the configured TLS verification and CA bundle and hands it to the SDK, including the keyless local `anthropic` endpoint.

Which Claude models work: every AI feature works on a Claude model that accepts a forced tool choice, as before, and HERD has a fallback for the models that refuse one. The seven structured calls (topology generation, template identity, recipe drafting, device plans, the mapping of a table's columns, the proposal of a device template, purpose classification) each ask the model to call one tool, and they first force that tool with `tool_choice` `{"type": "tool", "name": ...}`. Anthropic documents that Claude Opus 5.5, Sonnet 5.5, Fable 5.1 and 5.2, and Mythos 5.1 and 5.2 refuse a forced tool choice with a 400 (`tool_choice: type "tool" and "any" are not supported for this model.`); on that refusal, or any other 400 or 422 to the forced request, the orchestrator asks for the same tool under a tool choice of auto with an instruction in the user message to call it, and retries once with a reminder if the reply does not call it, unless the reply stopped at `AI_MAX_TOKENS` (a retry would send the same cap). A reply that still does not call it answers the route's usual 502. When the first request under auto is refused too, the error logged is the forced request's. On those six models each route request therefore makes one refused request (it reports no tokens, so none are metered) before its first structured call, and once a request under auto has been answered the orchestrator remembers the refusal for the rest of that route request; the model's answer is validated exactly as before. This follows Anthropic's published documentation for those models and is tested against HERD's scripted AI mock; it has not been run against a live model that refuses a forced choice. Anthropic documents the other current Claude models (for example Claude Sonnet 4.6, Opus 4.8, Opus 5, Sonnet 5, Haiku 5.5, and Fable 5) as accepting a forced choice; they get exactly the request they got before. HERD keeps no list of models: it follows the endpoint's answer, so a model that Anthropic later documents as refusing a forced choice takes the same fallback without a HERD change.

Token budget on those models: HERD sends no `thinking` field, and Anthropic documents that these models then run with adaptive thinking, that a request under a tool choice of auto may think before it calls the tool, and that `max_tokens` caps thinking and the answer together. So the request under auto spends part of `AI_MAX_TOKENS` (default 4096) on thinking, and a large answer (a big topology proposal or a recipe draft) may need a higher `AI_MAX_TOKENS`. This follows the published documentation; it has not been observed on a live model. Since issue #2634 an answer of any structured call that stopped at the cap, or at the model's context window, is never read, whatever it holds: it is logged as `ai_structured_call_stopped_at_max_tokens` with the tool name, and the route answers a 502 that says that the answer was cut off and what helps. An answer that the endpoint itself says not to use (Anthropic `refusal`, `pause_turn`, `schema_enforcement_failed`; OpenAI `content_filter`), and one with two different calls, are not read either and answer the route's usual 502. The same call given twice is read once, but not by topology generation and Create with AI, which refuse any second call. The same fallback applies to the `openai_compat` provider, whose forced choice is `{"type": "function", ...}`, if its endpoint refuses that with a 400 or 422. The reservation assistant never forces a tool and is not affected.

## Troubleshooting

- **`/api/ai/status` returns `{"enabled": false}` after the switch**: the orchestrator does not see the new config. Check `docker compose exec ai-orchestrator env | grep AI_` to confirm the env actually reached the container. If the env is correct but the status is wrong, the container is still the pre-edit one; rerun `docker compose up -d --force-recreate ai-orchestrator`.
- **`/api/ai/status` returns `{"enabled": false, "degraded": true, "reason": "..."}`**: settings look sufficient but the provider failed to CONSTRUCT (issue #606), for example an `AI_CA_CERT` path that does not exist, or an SDK/http-client version mismatch. `reason` is the exception class name only (never the message, which can carry a base URL or key material); check the ai-orchestrator container logs for the full `ai_status_construction_probe_failed` or `ai_client_construction_failed` line. The result is cached for 30 seconds, so a config fix needs up to that long (or a container recreate, which resets the cache) to be reflected.

- **`/api/ai/status` returns 503 `This part of HERD is not answering right now. Try again in a moment.`**: no service took the request. Either the URL is wrong (a path under `/api` that no service owns) or the ai-orchestrator container is not up or not healthy yet (the gateway routes only to healthy containers). Wait a few seconds and retry, or `docker compose ps ai-orchestrator` to confirm health.

- **TLS handshake error from a local self-signed LLM**: set `AI_TLS_VERIFY=false`. The error in `ai-orchestrator` logs will mention `SSLCertVerificationError` or `CERTIFICATE_VERIFY_FAILED`.

- **Tool calls do not happen, loop returns raw text**: the local server is not configured for tool-use. For vLLM, this means missing `--enable-auto-tool-choice` or a wrong `--tool-call-parser`. Fix the server config, not HERD.

- **AI features work but responses are obviously low quality**: the model is too small for the surface. Try a larger model, especially for the reservation assistant which is the most demanding.

- **`/api/ai/generate` returns "AI referenced unknown templates"**: the model proposed a template name that does not exist in your inventory. Either the stack is unseeded (`make seed` to populate; see [seedtools/](../seedtools/)) or your user account lacks visibility into the required device groups.
