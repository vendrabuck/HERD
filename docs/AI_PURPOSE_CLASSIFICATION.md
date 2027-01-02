# AI Purpose Classification

Phase 2 of issue #646 (lab purpose classification). Phase 1 (the manual
`purpose_category` field, the taxonomy, and reporting breakdowns) lives in
the reservations service; see `docs/design/0013-lab-purpose-classification.md`
(ADR 0013) for the full decision record, including the taxonomy and the
confirmed-versus-suggested split. This document covers phase 2's two
AI-orchestrator endpoints: what they take, what they return, which signals
feed the model, and the privacy tradeoff of including reservation assistant
transcripts; plus the reservations-service endpoint that calls the internal
one on demand for a single reservation (issue #808, below), since its
contract is defined entirely in terms of the internal endpoint's own outcome
taxonomy.

Both endpoints are dark by default behind `AI_PURPOSE_CLASSIFICATION_ENABLED`
(see `docs/ENV_VARS.md`) and additionally require the AI provider to be
configured (`ai_is_configured()`); `GET /api/ai/status` reports the combined
state as `purpose_classification: bool`.

## Two endpoints, two passes

### `POST /api/ai/classify-purpose/preview` (creation pass)

Called by the create-reservation modal while the user is still filling out
the form, so it runs on the caller's own JWT and has no reservation yet:
there is only a candidate topology and/or a device/dynamic-template
selection. While the feature is on, the modal makes this call by itself, without a
click: about 0.7 seconds after the last change, once the purpose text is 12 characters
or longer or a topology is selected, and again after each later change. So the text of
an unfinished purpose, and the names and templates of the selected devices, reach the
provider before the reservation is created and also when it never is. Body:

```json
{
  "categories": ["qa_regression", "feature_development", "other"],
  "purpose": "regression pass ahead of the 4.2 release",
  "topology_id": "…uuid or null…",
  "device_ids": ["…uuid, only if selecting devices directly…"],
  "dynamic_requests": [{"template_id": "…uuid…", "count": 2}]
}
```

`categories` is required and non-empty; the orchestrator is deliberately
taxonomy-agnostic (it never hardcodes the reservations service's category
list), so the caller always supplies it. The modal prefills its category
select with the top result and shows the full distribution as percentages;
the user may accept it or pick something else, and whatever they submit is
an owner pick (ADR 0013 point 10), not an AI suggestion.

### `POST /api/ai/internal/classify-purpose` (end-of-reservation pass)

Called by the reservations service's purpose-classify reconciler once a
reservation reaches a terminal state, authenticated with `X-Internal-Token`
(no user JWT: this is a background job). Since issue #702 this reconciler
runs on its own loop (`PURPOSE_CLASSIFY_INTERVAL_SECONDS`, see
`docs/ENV_VARS.md`), separate from the reservations expiration sweep: it is
the only reconciler bound by an LLM call rather than a DB or fast HTTP round
trip, so it no longer shares a loop with the reconcilers that must not be
delayed behind a slow or hung orchestrator. Body:

```json
{
  "reservation_id": "…uuid…",
  "categories": ["qa_regression", "feature_development", "other"],
  "purpose": "regression pass ahead of the 4.2 release",
  "user_id": "…uuid, the reservation owner…",
  "device_ids": ["…uuid…"],
  "topology_id": "…uuid or null…",
  "dynamic_requests": [{"template_id": "…uuid…", "count": 2}],
  "start_time": "2026-09-01T09:00:00Z",
  "end_time": "2026-09-01T17:30:00Z",
  "status": "COMPLETED"
}
```

The result is stored as a suggestion, not written directly to
`purpose_category`; it waits for an admin to accept, override, or dismiss it
on the `/admin/purpose-review` page. A second call for the same reservation
(a later terminal transition, or an admin-triggered backfill) may revise an
earlier suggestion.

## Response shape (`PurposeClassification`, shared by both endpoints)

```json
{
  "distribution": [
    {"category": "qa_regression", "probability": 0.71},
    {"category": "feature_development", "probability": 0.24},
    {"category": "other", "probability": 0.05}
  ],
  "top_category": "qa_regression",
  "pass": "creation",
  "model": "claude-sonnet-4-6",
  "rationale": "Purpose text and device mix (regression-lab switches) both point at a QA pass.",
  "generated_at": "2026-09-04T04:50:00Z",
  "signals_used": ["purpose_text", "topology", "dynamic_templates"]
}
```

`distribution` is sorted by probability descending and always sums to 1.0
across exactly the categories the caller supplied (a category the model
never mentioned appears with probability 0.0, sorted last). `pass` is
`"creation"` from the preview endpoint and `"end"` from the internal one.
`rationale` is cut to 500 characters.
`signals_used` lists which of the signals below actually made it into the
prompt for this call; a signal that failed to fetch (see below) is simply
absent, never a reason to fail the request.

A `502` with detail `Purpose classifier returned no usable distribution` means
the model's answer had no distribution recognizable against the supplied
categories, even after one retry.

## The internal route's error taxonomy, and how the reconciler reads it (issue #706)

`POST /internal/classify-purpose` can answer 403 for two unrelated reasons:
`AI_PURPOSE_CLASSIFICATION_ENABLED` is off (`require_purpose_classification`),
or the caller's `X-Internal-Token` does not match this service's
`INTERNAL_API_TOKEN` (`_check_internal_token`). Both are the same status
code, but only the first means "not available yet"; the second is a
configuration problem (an out-of-sync token after a rotation) that will not
resolve itself on a later tick or a later row. The two are distinguished by
body shape, not status code: the flag-off refusal carries the structured
detail `{"error": "purpose_classification_disabled", "message": "Purpose
classification is disabled"}` (`PURPOSE_CLASSIFICATION_DISABLED_DETAIL` in
`app/routes/purpose_classification.py`); the bad-token refusal carries the
plain string `"Invalid internal token"`. The reservations-service reconciler
checks for the structured marker (with a fallback to the exact legacy
plain-string detail, for a pre-#706 orchestrator image) before treating a 403
as feature-off; any other 403 is logged at WARNING as a likely internal-token
mismatch, not silently folded into "the feature is off there".

The reconciler's outcome taxonomy, all documented in
`services/reservations/app/services/purpose_service.py`'s `classify_purpose_one`:

- `ok`: a suggestion was stored, or the row was already resolved.
- `feature_off`: 403 with the disabled marker (or the legacy string), or 404
  (a mixed-version deployment where reservations was upgraded first and the
  running orchestrator does not expose this route yet). Ends the tick; no
  attempt counted.
- `unusable`, `model_timeout` (issue #2648): a 502 or 503 whose `reason` says
  that the refusal is this row's own: the model answered and the answer cannot
  be used (`answer_unusable`, `answer_cut`), or its request ran out of time
  (`model_timeout`). Increments `purpose_classify_attempts` and the tick
  continues: each can come back at every tick, and before, the first such row
  stopped the classification of every row behind it.
- `owner_quota` (issues #706 and #2648): a 429 whose `reason` is `owner_quota`,
  the owner's spent daily quota. No attempt is counted, since the refusal comes
  before any model is asked and ends with the day, and the tick continues with
  the rows of other owners. The owner's rows are classified by the first ticks
  after the quota is back.
- `request_refused` (issue #2648): a 502 whose `reason` is `request_refused`, the
  provider's 400, 413, or 422. The tick continues, and when it ends an attempt is
  counted only if the provider answered for another row of it: a prompt longer
  than the context window is one row's, a setting the endpoint refuses is every
  row's, and the status is the same (RES-PURPOSE-19).
- `transient`: a 429 or a 5xx other than 500 with any other `reason` or none (the
  provider's own error or rate limit, an outage, no provider configured, an
  orchestrator that failed by itself before it asked a model
  (`failed_before_asking`, issue #2662: its database, its connection pool), a proxy
  that did not get the orchestrator's answer), or a call that never reached the
  orchestrator or lost the connection before its answer: refused, no such host,
  `httpx.ConnectTimeout`, `httpx.PoolTimeout`, `httpx.WriteTimeout`, and every
  other error but `httpx.ReadTimeout`. Ends the tick; no attempt counted,
  so an outage costs no row an attempt. A model endpoint can also fail this way
  on one row's prompt at every tick, so a tick that ends before the provider
  answered for any row sends the row it ended on to the back of the queue
  (RES-PURPOSE-6). An orchestrator of before issue #2648
  sends no `reason`: until it is upgraded too, a row with an unusable answer
  ends the tick that asks for it.
- `timeout` (2026-09-05 amendment, issue #706 follow-up): the call raised
  `httpx.ReadTimeout`, so the orchestrator had the whole request. Unlike the
  transient outcomes, such a timeout is per-row evidence, not provider-wide evidence: it costs the provider up to
  `purpose_classify_timeout_seconds` trying to answer THIS row, so it
  increments `purpose_classify_attempts` and the reconciler continues to the
  next row in the same tick instead of ending it. Without this distinction,
  one reservation whose call happened to exceed the timeout could end every
  tick before reaching any row behind it, oldest-requested-first, a
  permanent head-of-line stall (observed live: the same row timed out on
  seven consecutive ticks with attempts still 0 while 45 eligible rows
  waited behind it). A provider uniformly slower than the timeout still
  burns every row's attempts, which `POST /admin/purpose/backfill` recovers
  from by resetting them.
- `forbidden`: 403 without the disabled marker. Ends the tick as `transient`
  does; no attempt counted, but logged at WARNING (not `feature_off`'s INFO) since this is a
  problem an operator needs to see and fix, not an expected state.
- `failed`: any other non-200 status (a 500 among them: an error of the
  orchestrator after it asked a model, whose tokens only the attempts bound), or a 200 whose body is not a usable
  suggestion: one that does not parse (not JSON, not UTF-8, or nested past the
  decoder's recursion limit), or anything but a JSON object with a string
  `top_category` (nested no deeper than 32 levels, with no number that is not
  finite, and no string or key holding a NUL or an unpaired surrogate), a JSON
  `null` included (issues #1543 and #1577; RES-PURPOSE-7 in
  `docs/specs/reservations.md`). Nothing is stored and the tick continues.
  Increments `purpose_classify_attempts`.

`reason` is a word of a closed set, `herd_common.purpose_refusal.PurposeRefusal`,
beside the `detail` of every 429, 502, and 503 of the internal route:
`{"detail": "AI classification failed", "reason": "provider_error"}`. The table
of the words is AI-PURPOSE-14 in `docs/specs/ai-features.md`.

## The on-demand per-reservation trigger (issue #808)

`POST /api/reservations/admin/purpose-review/{reservation_id}/classify`,
admin-only (see `docs/ROLES.md`), runs `classify_purpose_one` (the exact
function backing the reconciler above) for exactly one reservation,
synchronously, instead of waiting for that reservation's turn in the
sweep's oldest-requested-first queue. It was added to fix a reused-stack
flake in `tests/integration/test_purpose_review_flow.py`: a slow local
classifier plus a long sweep backlog could push a freshly cancelled test
reservation's suggestion past the test's poll budget, purely from queue
position (issue #808). Operationally it doubles as the retry path for one
exhausted row, since it does not check `purpose_classify_max_attempts`; an
operator who wants the whole backlog retried still uses
`POST /admin/purpose/backfill`.

No request body; the path carries the reservation id. Response:

```json
{
  "reservation_id": "…uuid…",
  "outcome": "ok",
  "purpose_suggestion": {"top_category": "qa_regression", "...": "..."}
}
```

`outcome` is the taxonomy above (`ok`, `timeout`, `transient`, `unusable`,
`forbidden`, `failed`), with `model_timeout` and `owner_quota` answered as
`transient` and `request_refused` as `failed`; `purpose_suggestion` is the stored suggestion after
this call (only `ok` ever sets one) or null. Every one of those outcomes is
still a 200: the endpoint call itself succeeded, the classification attempt
did or did not, and `outcome` says which. The one exception is
`feature_off` (403 with the disabled marker, or 404, exactly as the
reconciler reads them): the trigger answers 503
`{"error": "purpose_classification_disabled"}` instead, matching how other
AI-gated endpoints in this codebase answer when unconfigured, since from
this endpoint's own caller's point of view "the classifier is not available
right now" is the same shape of problem `ai_is_configured()` being false
is elsewhere.

Two more responses have nothing to do with the classifier: 404 for an
unknown reservation, and two 409s ahead of any orchestrator call:
`{"error": "not_eligible"}` when `purpose_classify_requested_at` is still
null (the reservation has not reached a terminal state), and
`{"error": "already_suggested"}` when `purpose_suggestion` is already set
(dismiss or override it through the accept/dismiss endpoints first).

The admin UI path (issue #822): the reservation detail modal on the
Reservations page shows a **Classify now** button to an admin on a COMPLETED,
CANCELLED, or FAILED reservation that has no suggestion. The Purpose Review
page lists only rows that already have a suggestion, so it carries a sentence
pointing at this button instead of a list of its own. The gate is
`canClassifyPurpose` in `frontend/src/lib/reservationStatus.ts`. It mirrors the
route's two 409s: the API does not expose `purpose_classify_requested_at`, so
terminal status stands in for it, and a reservation that went terminal before
the stamp existed and was never backfilled still shows the button and answers
409 `not_eligible`. The button is disabled while the request is in flight, and
the response is rendered as follows (wording in
`frontend/src/lib/purposeClassify.ts`):

| Response | What the admin sees |
|---|---|
| 200 `ok` | Success toast naming the suggested category; the button leaves and the reservation and Purpose Review queries refetch |
| 200 `timeout`, `transient`, `unusable`, `failed`, `forbidden` | A neutral toast with a plain sentence for that outcome and a hint to check the AI orchestrator; the button stays for a retry |
| 503 `purpose_classification_disabled` | The toast "Purpose classification is disabled."; the button stays |
| 409 `already_suggested` or `not_eligible` | A plain toast; the button leaves and the queries refetch |
| 404 or anything else | The response's string detail, else "Failed to classify purpose" |

Concurrency with the sweep is accepted, not locked: the sweep may be
classifying the same row in the same window the trigger is called for it
(both become eligible the moment `purpose_classify_requested_at` is set).
Both write the same suggestion shape through independent short sessions; the
last commit wins. There is no claim column and no row lock, the same
posture the rest of this reconciler's writes already take.

## Signals

Both endpoints assemble a compact, XML-tagged prompt block from whatever
signals are available, then ask for one forced `classify_purpose` tool
call through the `LLMProvider` abstraction (see
`app/services/purpose_classifier.py`), the same forced-tool-call pattern the
recipe-drafting and topology-generation endpoints already use. An answer with no
usable distribution is asked for once more, with the same prompt.

| Signal | `signals_used` name | Preview (creation) | Internal (end) | Source |
|---|---|---|---|---|
| The `purpose` field, verbatim | `purpose_text` | yes, if given | yes, if given | request body |
| Device names and templates, with the template's vendor and model | `topology` | yes, from the topology's canvas (cabling) + inventory | yes, per device (inventory) | cabling `GET /topologies/{id}` + inventory `POST /devices/batch` (preview); inventory `GET /devices/{id}/internal` (internal, no batch endpoint exists for the internal-token path) |
| Wiring shape (layer counts) | `topology` (preview), `fork` (internal) | from the topology canvas's edges, when its devices could be read | from the fork's resolved connections | cabling canvas `edges` (preview) / cabling `GET /internal/forks/{reservation_id}` `connections` (internal) |
| Dynamic template names | `dynamic_templates` | yes, if `dynamic_requests` given | yes, if `dynamic_requests` given | inventory `GET /templates/{id}` (preview) / `GET /templates/{id}/internal` (internal) |
| Config-apply job names and counts | `config_apply_jobs` | not applicable (no reservation yet) | yes, per device: every apply job the device ever had, not only this reservation's, and at most 20 names | inventory `GET /devices/{id}/apply-jobs/internal` (new, internal-token only; see below) |
| Fork version count | `fork` | not applicable | yes | cabling `GET /internal/forks/{reservation_id}` `versions` |
| Duration and terminal status | `duration_status` | not applicable | always | request body (`start_time`, `end_time`, `status`) |
| Reservation assistant transcripts | `transcripts` | never (no reservation yet) | yes, when `AI_PURPOSE_INCLUDE_TRANSCRIPTS=true` (the default): the newest messages, up to about 12,000 characters | this service's own `assistant_conversations`/`assistant_messages` tables |

**Not a signal, by design:** the natural-language generation prompt for an
AI-built topology. Nothing in this service or in cabling's `Topology` model
persists that prompt once a topology is committed
(`app/services/committer.py` builds `canvas_data` on the fly from the
accepted proposal and never writes the original prompt anywhere durable), so
there is nothing to fetch. If a future change starts persisting it, this is
the natural place to wire it in as an additional signal.

**Not a signal, out of scope (ADR 0013):** uploaded bulk-import file
contents, and anything from device configuration contents or secrets.

### The config-apply job summary has its own inventory endpoint

The end-of-reservation signal is config-apply job names and counts, never job
contents or configs. Inventory's apply-job listing for people
(`GET /devices/{device_id}/apply-jobs`) requires a user JWT, which the
internal, no-acting-user reconciler call never has, so inventory answers this
one on an internal endpoint: `GET /devices/{device_id}/apply-jobs/internal`
(`X-Internal-Token`), returning `{"count": int, "names": [str, ...]}` where
`names` is the deduplicated, non-null set of the associated config versions'
free-text `description` field (a label the version's author wrote, or the
assistant when it proposed the version), not the version's `config` JSON. Both
cover the device's whole history: jobs of earlier reservations and other people
are counted, and their labels are among the names. See
`services/inventory/app/routers/apply_jobs.py`.

### Signal-fetch failures never fail the request

Every external fetch (inventory, cabling, the transcript read) is wrapped
independently: a non-2xx response, a transport error, or a malformed body is
logged as a warning and that signal is simply dropped from both the prompt
and `signals_used`. Classification proceeds with whatever signals succeeded;
in the worst case (every fetch fails), the preview endpoint still has
`purpose_text` if the caller supplied one, and the internal endpoint always
has `duration_status` (derived from the request body, never fetched) plus
`purpose_text` if given.

## Privacy note on transcripts (ADR 0013 point 11)

Reservation-assistant transcripts are user-authored chat that was already
sent to the configured AI provider once, when the user actually asked the
assistant a question. The end-of-reservation classifier pass sends that same
text again, to the same provider, alongside the reservation's structured
metadata (device names, purpose text, duration, and so on). No new provider
or data path is introduced by this feature; it is a second call to the
provider you already configured.

A deployment that must not resend user chat text sets
`AI_PURPOSE_INCLUDE_TRANSCRIPTS=false`. The creation-pass preview endpoint
never includes transcripts regardless of this flag, since no reservation (and
therefore no transcript) exists yet at that point.

## Transcript retention until classification (issue #1039)

The idle-conversation sweeper normally deletes a conversation once it has gone
`ASSISTANT_CONVERSATION_TTL_HOURS` (default 24) without use. While this service
would send transcripts to the classifier (`AI_PURPOSE_CLASSIFICATION_ENABLED`
and `AI_PURPOSE_INCLUDE_TRANSCRIPTS` both on), the sweeper instead keeps an idle
conversation when its reservation:

- is not terminal yet (`PENDING`, `PENDING_PROVISION`, or `ACTIVE`), or
- is terminal (`COMPLETED`, `CANCELLED`, or `FAILED`) and its end-of-reservation
  classification is still pending: `purpose_classify_requested_at` is set, there
  is no suggestion yet, and the sweep has not used up the row's attempts
  (`purpose_classify_attempts` below `PURPOSE_CLASSIFY_MAX_ATTEMPTS`).

So the transcript the end pass is meant to read is still there when it reads
it. Once the suggestion is stored, the next sweep after the TTL deletes the
conversation as usual. The sweeper asks reservations'
`GET /internal/{id}` (internal token) once per reservation per cycle, which
reports `status` and `purpose_classification_pending`. The check fails closed:
when reservations cannot answer (transport error, a non-200 other than 404, a
malformed body), the conversation is kept until a later cycle gets an answer.
A 404 means the reservation does not exist, and its conversations are deleted.
With either flag off nothing reads transcripts, so the plain idle TTL applies
and the sweeper makes no lookups.

A terminal reservation whose classification never produces a suggestion stops
being pending when the sweep's attempt cap is reached (issue #1067), because the
sweep never selects it again; its idle conversations are then deleted by the
next sweep after the TTL. Classify now still works on such a row, without the
transcript once it is gone, and the admin backfill resets its attempts, which
makes it pending again.

HERD reads no credential, secret value, or device configuration for the prompt of
either pass. Text is sent as it was written: a purpose, a description, and, while
`AI_PURPOSE_INCLUDE_TRANSCRIPTS` is on, your chat messages and the assistant's replies,
which can quote the configurations and run output its tools read. `field_data` is never
forwarded,
config versions contribute only their free-text `description` label (never
their `config` JSON), and the transcript extraction keeps only `TextBlock`
content from `USER`/`ASSISTANT` turns, skipping `TOOL`-role echoes and
`ToolUseBlock`/`ToolResultBlock` content entirely.

## Metering

Every classify call (including the retry, if one happens) is metered through
the same `ai_usage` table and `usage_repo.enforce_quota`/`record_usage` hooks
every other AI feature uses, so it counts against `AI_DAILY_TOKEN_QUOTA` like
topology generation, the assistant, and recipe drafting. A classification
that fails after reaching the provider (no usable distribution after the
retry, or a model failure on the retry) books the tokens its attempts
reported through `usage_repo.record_failed_usage` (issue #1034). The preview
endpoint meters against the calling user; the internal endpoint meters
against the reservation's owner (`user_id` in the request body), since there
is no other acting user for a background call.

## Operating it

Neither orchestrator endpoint is where an admin actually works with
suggestions day to day; that surface, the review queue, accept/override/
dismiss, and the `Classify history` backfill action, lives in the
reservations service and is described in `docs/ADMIN_HANDBOOK.md` (the
Utilization report section, "Purpose review" and "Classify history
(backfill)" entries). One reservation can be classified without waiting for the
sweep and without a full backfill: the **Classify now** button of the reservation's
detail modal, or the `POST /admin/purpose-review/{id}/classify` route behind it
(issues #808 and #822).

Privacy, restated from above since it is the one operating decision most
likely to matter to a deployment: the end-of-reservation pass resends the
reservation's own assistant transcripts to the same AI provider already
configured for everything else HERD does with it. Nothing new is exposed
that a chat with the assistant did not already expose once. Set
`AI_PURPOSE_INCLUDE_TRANSCRIPTS=false` if a deployment must not resend that
text; both classification endpoints keep working on the remaining
structured signals with the flag off.
