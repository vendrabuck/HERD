# AI-Assisted Recipe Authoring

Issue #28; design in [docs/design/0005-ai-recipe-authoring.md](design/0005-ai-recipe-authoring.md).
An administrator describes a dynamic-resource recipe in natural language; the
AI drafts the driver package; the execution sandbox validates it; the admin
reviews, iterates, and explicitly approves the upload. AI drafts, a human
commits: the same shape as topology generation's generate/commit split.

## Enabling it

Dark by default. Three conditions must all hold:

1. An AI provider is configured (`ai_is_configured()`, the same gate as every
   AI feature; see [AI_PROVIDERS.md](AI_PROVIDERS.md)).
2. `AI_RECIPE_AUTHORING_ENABLED=true` on the ai-orchestrator service. The
   drafting endpoints return 403 `AI recipe authoring is disabled` when off;
   enforcement is at the route boundary, mirroring `AI_WRITE_TOOLS_ENABLED`.
3. The caller is an admin or superadmin.

`GET /api/ai/status` reports the flag as `recipe_authoring`; the frontend
renders the **Draft with AI** button on the Drivers page (Administration menu) only when both
`enabled` and `recipe_authoring` are true. The ai-orchestrator also needs
`INTERNAL_API_TOKEN` to reach the validator (the service also uses it for the purpose
classification signal reads and the transcript-retention lookup; see
[ENV_VARS.md](ENV_VARS.md)).

## The flow

1. `POST /api/ai/recipes/draft` `{prompt, hypervisor_type?}`. The service
   forces a single structured `draft_recipe` tool call; the model returns the
   complete `driver.py`, a small metadata subset (name/version/notes), and an
   explanation for the reviewer.
2. The service assembles the package, injecting the owned metadata fields the
   model is never trusted with: `connection_type: Hypervisor`,
   `supports_dry_run: true`, and provenance (`generated_by`, `draft_id`,
   `generated_at`).
3. The package goes to execution's internal `POST /internal/validate-package`:
   AST structural checks (the unapproved code is never imported in-process),
   the stricter generated-recipe policy (stdlib-only, no inline credentials,
   dry-run declared), config-schema extraction, and a sandboxed dry-run of
   the full lifecycle against a synthetic context on the reserved `.invalid`
   TLD. The lifecycle includes a keyed destroy, `destroy_instance` called
   with `instance_ref=None` and reported as the step
   `destroy_instance (no instance_ref)` (issue #937): a draft whose destroy
   raises or fails without an `instance_ref` is red. Under dry-run a compliant
   draft answers before any lookup, so the step proves the draft accepts the
   call and returns the right shape, not that it really finds the instance by
   its request-id-derived name; the reviewing admin checks that in the code.
   `create_instance` and `destroy_instance` are judged by the execution
   consumer's own rule: an explicit `"success": true`, and a non-empty string
   `instance_ref` from create. The drafting prompt tells the model to name
   instances from `HERD_request_id` and to resolve a keyed destroy by that
   name. See the generated-recipes section of
   [DRIVERS.md](DRIVERS.md).
4. On a red report the errors are flattened and fed back to the model, up to
   `AI_RECIPE_MAX_ATTEMPTS` (default 3) total attempts. The last draft
   the model gave persists either way; a red report is presentable and the
   admin sees exactly what failed. An answer that cannot be read, or that holds
   no `driver.py`, uses up an attempt and is never stored: the draft before it
   stands, and a run with no draft at all answers a 502 and stores nothing.
   Each model request of a draft or a refine ends within
   `AI_STRUCTURED_CALL_TIMEOUT_S` (300 seconds), and all of one request's model
   requests within `AI_STRUCTURED_DEADLINE_S` (600 seconds); a draft that runs out
   answers 502 `AI recipe drafting failed` and makes no further model request (see
   [AI_PROVIDERS.md](AI_PROVIDERS.md#time-limits-for-a-slow-local-server)).
   An answer longer than `AI_MAX_TOKENS` (default 4096) is cut off by the model's
   server. It ends the run with a 502 that says so, and nothing of it is stored: a
   refine leaves the draft as it was. The answer always holds the complete
   `driver.py`, so a draft that just fitted may not fit any more once something is
   added to it.
5. The admin reviews in the drivers-page panel: the code, the metadata, the
   validation report, and the per-method dry-run transcripts. Iterate with
   `POST /api/ai/recipes/draft/{id}/refine` `{feedback}`; fetch any draft
   with `GET /api/ai/recipes/draft/{id}`.
6. Approval is the admin's explicit click: the panel submits the returned
   archive through inventory's existing admin `POST /drivers` endpoint under
   the admin's own JWT, with the connection type pinned to Hypervisor (**Approve and
   upload**). The panel refuses to upload a draft that failed validation (use
   **Download package** and finish by hand if you want it anyway). The
   ai-orchestrator itself cannot upload a driver.

## What is sent and stored

The provider is sent your prompt and the hypervisor type you typed. A repair round or a
**Refine** also sends the current draft's two files and either the validator's errors or
your feedback. HERD sends no hypervisor address, credential, device, or reservation: a
draft sees the names of the context keys, never their values.

Each draft is one stored row in the ai-orchestrator's schema: who asked, the prompt, the
hypervisor type, the two files, the explanation, the validation report, the attempts, and
the model. A refine overwrites the files and the report of the same row; the feedback text
is not stored. Drafts are kept until someone deletes them in the database: HERD deletes
none, has no route that deletes or lists them, and any admin who has a draft's id can read
it. The panel shows only the draft it made, so closing it loses the way back to that draft
in the web UI. A package you approve is stored by inventory as any uploaded driver is.

## Cost and quota

Every drafting attempt a draft or refine request spends (including auto-repair
rounds) is metered through the `ai_usage` table and counts against
`AI_DAILY_TOKEN_QUOTA` when a quota is configured. That holds when the request
fails too (issue #1034): the provider-reported tokens of the attempts that ran
before a validator outage or a model failure are still booked, so a failing
request cannot be repeated without limit. An attempt whose provider call never
got an answer books nothing. A caller over quota gets 429 before the provider
is called.

## Failure modes

| Symptom | Meaning |
|---|---|
| 403 `AI recipe authoring is disabled` | The flag is off on ai-orchestrator. |
| 503 `AI orchestrator is not configured` | No usable AI provider (same as every AI feature). |
| 503 `AI provider is unreachable` | Provider transport failure. |
| 502 `AI recipe drafting failed` | The model's answer did not call the tool, held a second call that differs, or is one its provider says not to use; the provider refused the request; or the time limit passed. |
| 502 `The AI's answer was too long and was cut off, so ...` | The model's answer reached `AI_MAX_TOKENS`, or the model's context window. Nothing was stored. Ask for a shorter recipe, or raise the limit that was met: `AI_MAX_TOKENS` on ai-orchestrator, which is then recreated, or the context window on the model's server. The log line `ai_structured_call_stopped_at_max_tokens` carries the answer's `output_tokens`: fewer than `AI_MAX_TOKENS` points to the context window. |
| 502 `The AI gave no draft that could be read, so ...` | No attempt of the run held a `driver.py`: the arguments of the model's calls were no JSON object, or the object had no `driver_py` text. Nothing was stored. Try again; if it stays so, the model or its server writes broken calls. The log has the line `recipe draft attempt <n> held no readable driver.py` for each attempt. |
| 503 `Recipe validator is unreachable` | Execution's validate-package endpoint could not be reached, or its report could not be read; a draft is never presented as reviewed when it was not validated. |
| 429 | Your daily AI token quota is used up. |
| 404 `Recipe draft not found` | The draft id of a read or a refine names no stored draft. |
| Draft returned with `valid: false` | The repair loop exhausted its attempts; the validation report in the response says exactly what failed. Refine, or download and fix by hand. |

## What v1 deliberately does not do

- Only the Hypervisor connection type (recipes); other driver contracts are
  future work.
- No live test against a real hypervisor before upload; post-upload testing
  remains the admin's existing manual step.
- No auto-upload under any flag combination.
- No `_deps/` vendoring in generated packages (hand-written packages keep it).
