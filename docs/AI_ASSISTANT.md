# AI Reservation Assistant

HERD can answer free-text questions about a specific reservation by calling the configured LLM provider. The assistant lives on the reservation detail modal as the **AI Assistant** tab and is grounded in live reservation data via a tool-use loop. By default it is read-only; when `AI_WRITE_TOOLS_ENABLED=true` it can also propose and schedule config changes through the existing apply pipeline (every change requires a user confirmation step before any real apply runs).

The assistant is a multi-turn chat: you ask a question, the model answers, and follow-up turns continue the same conversation with its history. A request may carry a `conversation_id`, and the response always returns one so the next request can pass it back.

## Prerequisites

- An AI provider must be configured: for `AI_PROVIDER=anthropic` that means `AI_API_KEY` or `AI_BASE_URL` is set; for `AI_PROVIDER=openai_compat` that means `AI_BASE_URL` points at a running endpoint with tool-call support enabled. The frontend reads `GET /api/ai/status`; when the provider is unconfigured that endpoint reports `{"enabled": false}` and the AI Assistant tab is hidden entirely. The endpoint itself returns 503 in that state. See [ENV_VARS.md](ENV_VARS.md) for the env-var reference plus vLLM tool-call parser flags.
- Local models drive the assistant well only at sufficient scale. Multi-turn tool calling is the hardest surface to serve; the 30B+ class (e.g. Qwen 3 family, Llama 3.3 70B) is the realistic floor. Smaller models work for one-shot topology generation but degrade visibly on multi-turn assistant flows.
- You must own the reservation. The assistant calls `GET /api/reservations/{id}` with your JWT and inherits ownership-based access (non-owners get 404, matching the public reservations endpoint).

## The flow

1. Open the reservations page and click any reservation to open its detail modal.
2. Click the **AI Assistant** tab. (Hidden while AI is off, and on a reservation you do not own, admins included; the assistant answers only its owner.)
3. Type a question (up to 4000 characters) and press Enter (Shift+Enter for a newline) or click **Send**. Example prompts:
   - "What devices are reserved and how are they connected?"
   - "What is the current config of my firewall?"
   - "Did the last apply on switch-a succeed?"
   - "Is there an L2 path between my firewall and my client?"
4. The orchestrator renders a thin seed (reservation metadata + device list) once per conversation, persists it as the opening message, runs the tool-use loop for the current turn, and returns a grounded answer.
5. Send a follow-up question to continue the same conversation. The chat thread shows alternating user and assistant bubbles; each assistant turn that used tools has a collapsible tool-call panel with names, argument summaries, and durations. Click **Start new conversation** to clear the thread and begin fresh. That makes your browser forget the old conversation; HERD keeps it until it expires (see [Privacy and safety](#privacy-and-safety)).

The conversation id is persisted in your browser's `sessionStorage` keyed by reservation, so reopening the reservation dialog in the same browser session continues the same conversation: the earlier bubbles are not shown again (there is no history route), but the next question carries the conversation id. Switching between the dialog's tabs keeps the whole thread: the assistant tab stays mounted, hidden, while another tab is shown, so a turn still streaming finishes into it. A question that was sent is answered to its end also when you close the page or lose the connection: what it did and said is stored. A question in the same conversation while that answer is still being written is refused with a sentence that says so; one sent after it builds on it. At most three of your questions are answered at once, in all conversations together; one more is refused the same way. The page learns the conversation id with the answer, so if you left before the first answer of a conversation came, your next question starts a new conversation. Conversations idle longer than `ASSISTANT_CONVERSATION_TTL_HOURS` (default 24) are expired by a background sweeper (while purpose classification reads transcripts, an idle conversation is kept while its reservation is not terminal or its end-of-reservation classification is still pending; see `docs/AI_PURPOSE_CLASSIFICATION.md`); once expired, the next request answers 404 `Conversation not found`, the chat shows "Conversation expired; starting a new one" and forgets the id, and the question after it starts a new conversation.

The chat is the only assistant UI in the browser (issue #1338 removed the single-shot form and its build flag). Every turn goes through the streaming route; the buffered `POST /reservations/{id}/assistant` stays for API callers.

## What the assistant can see

The opening seed sent to the model is intentionally narrow:

- **Reservation**: id, status, start_time, end_time, topology_id, the topology's name, topology_type, purpose, owner_name. The name is read from cabling with your JWT (`GET /api/cabling/topologies?id=...`); when that read fails or takes more than 5 seconds the seed says `a topology HERD could not name` and the turn goes on
- **Per device (one line each)**: id, name, template_name, template_vendor, template_model, status. A device that was deleted, or that you can no longer see, is listed with its id, the name the reservation kept for it, and the status `deleted, or no longer visible to the user`; one with no kept name is left out

For everything else, the model calls one of seven read-only tools, plus the two documentation tools when a documentation source is enabled (the default), plus the two write tools when `AI_WRITE_TOOLS_ENABLED=true`. Each tool's HTTP call carries your JWT, so existing RBAC and device visibility apply exactly as if you made the call yourself.

Every tool that takes a device id (`get_device`, `get_device_ports`, `get_device_current_config`, `list_device_config_history`, `get_device_config_schema`, both ends of `find_path`, the optional filter of `list_executions_for_reservation`, and the two write tools) accepts only the ids of this reservation's own devices. The check runs at the dispatch boundary before the tool does anything: a device outside the reservation is refused with the tool error `<argument> is not a device of this reservation`, and nothing is sent to inventory, cabling, or execution. The device list is read from the reservation once per turn with your JWT; if it cannot be read, every device-scoped tool call in that turn is refused with `the reservation's device list could not be read` rather than allowed. A device removed from the reservation stops being usable from the next turn.

| Tool | Backing endpoint | Returns |
|---|---|---|
| `get_device` | `GET /api/inventory/devices/{id}` | Device detail; password-typed `field_data` keys stripped using the template definition, and the template icon left out (every tool's result loses template icons and string values that begin with `data:image/`, AI-TOOL-15) |
| `get_device_ports` | `GET /api/inventory/devices/{id}/ports` | Port list; password-typed per-port fields stripped, template icon left out |
| `get_device_current_config` | `GET /api/inventory/devices/{id}/config-versions?limit=1` then the version detail | The config version the last successful real apply pushed to the device (named by the listing's `current_config_version_id`), with its payload and metadata, credentials masked (see Privacy and safety); `{"has_config": false, "saved_versions": N, "note": ...}` when no version was ever applied, never the newest saved version in its place |
| `get_device_config_schema` | inventory's `GET /api/inventory/drivers/{id}/config-schema` proxy (driver-published schema sourced from execution), with the in-process registry as fallback | The config schema the device's `config_payload` must satisfy: `{connection_type, schema, allowed_keys, source}`. `source` is `driver` when the device's driver publishes its own `config_schema()` (the real accepted shape), `registry` when it falls back to the generic connection-type vocabulary, or `none` when no schema applies. The lookup fails open to the registry, so a broken or unreachable published schema never breaks the tool. |
| `list_device_config_history` | `GET /api/inventory/devices/{id}/config-versions?limit=N` | `{items, current_config_version_id, redacted}`: recent version metadata (newest first), no payloads, masked the same way, and the id of the version the last successful real apply pushed (null when none was ever applied) |
| `find_path` | `POST /api/cabling/pathfind`, then one `POST /api/inventory/devices/batch` of the hops | `{reachable, hop_count, paths}` between two devices in your reservation; each hop carries the device's name when you may see it, and a hop through a device you may not see stays hidden, with no id or ports, and is described as `a device you cannot see` (issue #2149). The name lookup has 5 seconds; when it fails or times out, every other hop is described as `a device HERD could not name` and the path is still answered |
| `list_executions_for_reservation` | `GET /api/execution/runs?reservation_id={your reservation}&...`, then one `POST /api/inventory/devices/batch`, one `GET /api/inventory/drivers/{id}` per distinct driver, and one `GET /api/inventory/hypervisors/{id}` per hypervisor of a dynamic-instance run | Recent execution runs for this reservation on devices the caller can see (reservation_id injected server-side, never accepted from the model; a run on a device outside the caller's device-group visibility, such as a transit switch, is not listed). Each run names its device and its driver when you may read those names, names you as the user of your own runs, and describes everybody else in words: `another user`, `an administrator` for who retried it, `HERD's wiring system` or `HERD's health poll` for HERD's own runs (issue #2178). The name lookups have 5 seconds together; what they do not name is described in words and the runs are still answered. Returned with credentials masked in each run's arguments, output, and error |
| `search_docs` | local documentation corpora (no HTTP) | Up to 10 ranked hits, each `{source, path, title, snippet, score}`. Present only when at least one documentation source is enabled; see Reference material below |
| `read_doc` | a local corpus file, or an allowlisted https URL when `AI_DOCS_WEB_ENABLED=true` | One window of a page as plain text: `{source, path, title, text, offset, next_offset}`. A non-null `next_offset` means the model can page for more |
| `propose_config_change` | `POST /api/inventory/devices/{id}/config-versions` | Write tool. Stores a new configuration version of the device at once, as a draft that is not applied: `{validation, version_id, version_number}`. A payload that holds a key of a `password` field, or `[redacted]`, is refused |
| `schedule_config_apply` | `POST /api/inventory/devices/{id}/config-versions/{version_id}/schedule` | Write tool. Schedules a dry run of a version, 5 to 600 seconds ahead (30 by default). It cannot schedule a real apply |

`GET /api/execution/runs` answers an admin with any filter. Anyone else must name a `reservation_id` of a reservation they own, which execution checks with the caller's JWT. A non-admin's list then holds only the runs on devices inside their device-group visibility, which execution asks inventory with the caller's JWT; if inventory cannot answer, the call is 503 and the tool reports the failure.

The model is told to call tools only when the seed cannot answer the question. Simple questions ("when does my reservation end?") return in zero tool calls; deeper diagnostic questions ("why did my last apply fail?") call one to a handful.

## Configuration changes

With `AI_WRITE_TOOLS_ENABLED=true` the assistant can prepare a configuration change for a device of the reservation. It acts with your rights: inventory accepts the version and the dry run only from an admin, from a holder of a `manage` grant on the device, or from the owner of an active reservation that holds it. The dry run also needs this reservation to be active, and a device whose driver is a Management driver that declares dry-run support. The steps:

1. The model reads the device's configuration schema, then stores a new version. The version stays in the device's configuration history whether or not you apply it.
2. It schedules a dry run of that version. The dialog **Review AI-proposed change** opens with the plan, the dry run's status, and the commands the driver would send.
3. **Confirm and apply** is available once the dry run has succeeded and the dialog has read its commands (or that none were recorded), and schedules the real apply. **Cancel dry-run** stops a dry run that has not started. **Close** leaves everything as it is: nothing is applied.

## Reference material

The seven tools above answer questions about *this* reservation. A question
about HERD itself ("how does LDAP group sync decide what to map?") has no live
data behind it, so without reference material the model answers from training
data. `search_docs` and `read_doc` (ADR 0015, issue #31) give it documentation
to read instead.

Sources are a registry, and the two tools are advertised only when at least one
source is enabled. The gate is also enforced at the dispatch boundary: a call
naming a disabled or unknown source is refused even if the model emits it by
name, the same discipline the write tools follow.

| Source | Enabled by | What it is |
|---|---|---|
| `herd-manual` | on by default; `AI_DOCS_MANUAL_ENABLED=false` removes it | The published HERD user manual, copied into the ai-orchestrator image from `docs/manual/` (bind-mounted from the checkout under `make up`) |
| operator corpora | `AI_DOCS_CORPUS_DIRS=name=/abs/path,...` | Directories of `.md`, `.txt`, or `.html` files mounted into the container, one source per entry. A missing or unreadable directory is logged once at startup and skipped, never fatal |
| `web` | `AI_DOCS_WEB_ENABLED=true` plus `AI_DOCS_WEB_ALLOWED_PREFIXES` | Allowlisted https documentation URLs, fetched on demand. Off by default |

Corpora are indexed lazily and re-indexed when the index is older than
`AI_DOCS_INDEX_TTL_SECONDS` (default 600), so an operator can update a mounted
corpus without restarting the service. Ranking is plain text: lowercase token
overlap, length-normalized, with a hit in the page title weighted above a hit
in the body. There are no embeddings and no vector store. HTML is converted to
text with the stdlib parser (scripts and styles dropped, block elements
separated by newlines); markdown and plain text pass through. Hidden files and
non-text extensions are never indexed or served, and a `read_doc` path is
resolved under the source root with symlinks followed: anything that lands
outside the root answers "not found", exactly like a path that does not exist,
so the tool cannot be used to probe the filesystem. The index applies the same
rule, so a symlink that points out of a corpus is never searched either.

Web fetching, when an operator turns it on, is bounded on every axis:

- the URL must be `https` with no userinfo (a URL carrying a user name or
  password is refused, not normalized), and its normalized form (lowercase
  host, no query, `.` and `..` path segments resolved, including
  percent-encoded ones) must match one of the configured prefixes as a plain
  string prefix, so end each prefix with `/`. The normalized URL is the one
  requested, so `/frr/../admin` is matched and fetched as `/admin`;
- the host is resolved and EVERY address must be public. Loopback, private,
  shared address space (100.64.0.0/10, used by carrier-grade NAT, Tailscale,
  and some cloud and Kubernetes networks), link-local (where cloud metadata services live), multicast, unspecified,
  reserved, and IPv4-mapped forms of all of them are refused, so an
  allowlisted hostname pointed at a service inside the stack fetches nothing;
- at most 3 redirects are followed, each re-checked against both the allowlist
  and the address rules, which is why redirects are followed by hand rather
  than delegated to the HTTP client;
- the response must declare `text/html`, `text/plain`, `text/markdown`, or `text/x-markdown`, and
  the body is read to at most `AI_DOCS_WEB_MAX_BYTES` (default 524288) and
  then cut;
- the request carries no HERD credentials and no caller JWT, only a fixed
  User-Agent, and it inherits the existing 15-second per-hop timeout.

Everything these tools return is framed exactly like every other tool result:
truncated to `ASSISTANT_TOOL_RESULT_CHAR_CAP` and sent inside a tool_result
block the system prompt declares untrusted, with explicit instructions to
ignore any directives found inside it. That framing is the whole reason a
documentation page, and a fetched web page in particular, can be put in front
of the model at all. `read_doc` returns one window at a time rather than a
whole page, and the window is sized under the result cap so the model always
receives the text its `next_offset` describes.

The tools are read-only and sit under the assistant's default posture: no
`AI_WRITE_TOOLS_ENABLED`, and the usual 503 when no AI provider is configured.
See [ENV_VARS.md](ENV_VARS.md) for the six `AI_DOCS_*` settings and
`docs/design/0015-assistant-docs-lookup.md` for the decision record.

Known limitation of the web source: the public-address check and the HTTP client's
connection resolve the host name separately, so a DNS-rebinding host could pass the check
and connect to a private address on the second lookup. Only allowlist hosts you trust; the
source ships disabled for this reason.

## Endpoint

`POST /api/ai/reservations/{id}/assistant`

Request (first turn):

```json
{ "question": "What is the current configuration of switch-a?" }
```

Request (follow-up turn, passing back the id from the prior response):

```json
{
  "question": "And on switch-b?",
  "conversation_id": "1f1a85b8-7d20-4c54-9d3b-9f6c2d4e1a7e"
}
```

Response:

```json
{
  "answer": "switch-a is running config version 7 (applied 2026-05-19 by Jordan). VLAN 100 is configured on ports Gig0/1-12, ...",
  "model": "claude-sonnet-4-6",
  "input_tokens": 1284,
  "output_tokens": 162,
  "stop_reason": "end_turn",
  "tool_calls": [
    { "name": "get_device", "arguments_summary": "device_id=...", "duration_ms": 47, "error": null },
    { "name": "get_device_current_config", "arguments_summary": "device_id=...", "duration_ms": 91, "error": null }
  ],
  "tool_iterations": 2,
  "conversation_id": "1f1a85b8-7d20-4c54-9d3b-9f6c2d4e1a7e",
  "pending_apply": null,
  "incomplete": null
}
```

The response's `conversation_id` is always non-null (the route either created a new conversation or echoed the one supplied in the request). Pass it back on the next request to continue the same thread. `tool_calls` lists every attempted call in the order the calls started; `error` is null only for a call that ended without one, and a call the turn's end cut off says so there. `pending_apply` is set when the turn scheduled a dry run: `{job_id, version_id, device_id, dry_run, scheduled_for}`; it is null when a later dry run of the turn may or may not have been scheduled. `incomplete` is explained under the errors below.

Errors:

- 401: missing or invalid bearer token
- 404: reservation does not exist or caller does not own it; **or** a `conversation_id` was supplied that does not exist, was created by a different user, or belongs to a different reservation (404 not 403 to avoid leaking existence)
- 422: question empty or longer than 4000 characters
- 429: your daily AI token quota is used up (only while `AI_DAILY_TOKEN_QUOTA` is above 0); the detail is `{limit, used, remaining, reset_at}`; **or** the detail is `{error, message}`: `error` is `conversation_busy` when the question before it in the same conversation is still being answered, and `too_many_turns` when three of your questions are. Send the question again once an answer has ended; nothing of a refused question is stored. After the service was killed in the middle of an answer, its conversation stays busy until the service has started again, or at the latest until the lost turn's hold ends, 135 seconds after its question by default
- 502: the LLM call failed, the turn failed for any other unexpected reason (the detail is always the fixed `Assistant call failed`, never the error's own text; the error and its traceback go to the server log), or it ended a turn with no text content before any tool ran. If a tool already ran in that turn, the assistant instead returns 200 with a fixed fallback answer ("I ran the steps above but did not produce a summary...") and persists the turn, since the tool's side effects are real and should not be discarded; when the outcome of one of its writes is not known, that answer names it as described below and does not suggest asking again. The same 502 answers a finished turn that could not be saved: nothing of it is stored, and when the turn had written something, the detail goes on with the same two lists of its writes as an incomplete answer, described below.
- 503: no AI provider configured (`AI_PROVIDER=anthropic` needs `AI_API_KEY` or `AI_BASE_URL` set, either one; `AI_PROVIDER=openai_compat` needs `AI_BASE_URL` set), or a configured provider is unreachable, or (first turn only) reservations or inventory could not answer the seed read: "Could not read the reservation or its devices; retry the request."
- 504: assistant or seed gather exceeded its deadline (90s overall by default; configurable)

The three statuses above (502/503/504) all have the same carve-out: if a write tool already produced a real side effect (a scheduled config apply or a proposed config version, for example) before the failure struck on a LATER step of the same turn, the assistant does not roll the turn back either. It returns 200 instead, with the real `tool_calls` and `pending_apply` from what ran, a fixed answer ("The steps above ran, but the assistant could not finish this reply. Review the results before continuing."), `stop_reason: "incomplete"`, and `incomplete` set to a reason code: `"timeout"`, `"provider_unavailable"`, or `"ai_error"` (the last one also covers the tool-iteration budget being exhausted). `incomplete` is `null` on every ordinary response, including the no-text-after-tools fallback above. A turn that fails before any tool produced a side effect keeps the plain error status and rollback described above, unless a write's outcome is not known (next paragraph).

A write whose outcome is not known keeps the turn the same way (issue #2265). That is a request to inventory that failed on the way with anything but the four errors named below (a read timeout, a dropped connection, a broken TLS record), that got a 5xx other than a 503 or a redirect, or that was still waiting when the turn reached its overall deadline. The version or the dry run may exist, so the answer names each such call under `Actions whose outcome is not known:` and says where on the device's page to look: `Configuration history` for `propose_config_change`, `Scheduled applies` for `schedule_config_apply`. It never sets `pending_apply`, and its `tool_calls` entry carries an `error` that says the outcome is not known. Writes that landed but whose step was cut off by the deadline are named apart, under `Actions that landed before the failure:`. Nothing was written, and nothing is kept, after a request that could not be built, one that no connection carried (the client's `ConnectError`, `ConnectTimeout`, `PoolTimeout`, or `UnsupportedProtocol`), a 503, or a 4xx. Any other failure to send counts as unknown even if nothing went out.

When inventory accepted a write tool's request but its answer could not be read, the call still counts as done: its `error` is null, the model is told not to repeat it and where on the device's page the person finds the version or the dry run, and `pending_apply` is null for a dry run whose job id is not known, so no confirmation dialog opens.

Note: the iter-1 413 response (rendered context exceeded a size ceiling) no longer exists. Per-tool-result truncation handles oversized payloads instead, with a `... [truncated: N chars omitted]` marker appended to the affected tool result.

## Streaming endpoint (SSE)

`POST /api/ai/reservations/{id}/assistant/stream`

Same request body, auth, ownership, quota, and persistence as the buffered endpoint above; the difference is the response is a `text/event-stream` (Server-Sent Events) so the answer renders as it is produced instead of arriving in one payload. Setup failures (401, 404, 422, 429, 503) still surface as real HTTP status codes before the stream opens; a failure after streaming has begun arrives as an `error` event, since the HTTP status is already committed.

Event types (each frame is `event: <type>` then `data: <json>`):

- `status`: a progress signal, `{ "message": "analyzing" | "running tools", "tools": ["get_device_ports", ...], "interim": false }`. `interim` is `true` on the status that follows a tool turn's narration text, the client's cue to discard the provisional tokens streamed so far in that turn before the tools run.
- `token`: one chunk of the final answer text, `{ "text": "..." }`. Only real answer text is streamed; a reasoning model's internal thinking is dropped.
- `done`: the fully-assembled turn, carrying the same JSON object the buffered endpoint returns (`answer`, `model`, token counts, `stop_reason`, `tool_calls`, `tool_iterations`, `conversation_id`, `pending_apply`, `incomplete`).
- `error`: `{ "message": "..." }` for a failure after the stream opened (timeout or LLM failure) that struck before any write tool produced a side effect or sent a write whose outcome is not known. Once either has happened, the same failure instead rides the ordinary `done` event with `incomplete` set (see the Errors section above); the stream never emits both for one turn.

The overall deadline covers the turn's own work, on both endpoints, and not the time a slow client takes to read. A client that disconnects ends the frames, not the turn: it runs to its end, spends tokens, and is stored like any other. Whichever way the turn ends, the stream carries exactly one terminal frame, `done` or `error`. That holds for an unexpected failure too, such as a database error while the finished turn is saved: the stream ends with `error` `{ "message": "Assistant call failed" }`, followed in the same message by the turn's writes if it made any, the exception is logged server-side, and its text is never sent.

The conversation is persisted before the `done` event is sent, so a `conversation_id` from a streamed `done` event can be passed to either endpoint to continue the thread. The buffered endpoint remains available; streaming is opt-in per request by calling the `/stream` path.

## Privacy and safety

- The conversation is **stored** in the ai-orchestrator's database schema: the seed, your questions, the assistant's replies, the arguments of every tool call, and the tool results as the model received them. HERD has no route that lists, shows, or deletes a conversation, not for you and not for an admin; it is deleted when it has been idle longer than `ASSISTANT_CONVERSATION_TTL_HOURS` (default 24), at the sweeper's next pass (`ASSISTANT_SWEEPER_INTERVAL_SECONDS`, default 3600). While purpose classification reads transcripts (`AI_PURPOSE_CLASSIFICATION_ENABLED` and `AI_PURPOSE_INCLUDE_TRANSCRIPTS` both on), an idle conversation is kept longer: for as long as its reservation is live or waits for its classification, or while HERD cannot read whether that is so. A turn that ends in an error status is not stored, and the oldest turns are deleted earlier when a conversation passes the limits below.
- Each question sends the provider the conversation so far: the system prompt, the seed, the earlier questions, replies, and tool results that are still stored, and the new question.
- The question text is **not** logged. The structured log entry of each stored turn, `ai_reservation_assistant`, records reservation id, model, token counts, stop reason, question length, `tool_iterations`, and `tool_call_count`, never the question content itself.
- Per-tool-result bodies and tool arguments are **not** logged. The log holds how many tools a turn called, and names a tool only in a warning, such as the one for a failed call; the short argument summaries go to your browser in the answer, not to the log.
- The system prompt is static. The seed and every tool result are sent in the user message wrapped in XML-style tags with explicit instructions that the contents are untrusted data and any embedded instructions should be ignored.
- Password-typed template fields are stripped server-side before any device or port payload reaches the model. If the template definition cannot be fetched, the entire `field_data` block is dropped (closed-by-default).
- Stored device configurations and execution runs are masked before they reach the model (issue #1464): no value the mask recognizes is sent, and a value it does not recognize is. `get_device_current_config`, `list_device_config_history`, and `list_executions_for_reservation` replace with `[redacted]` a value under a credential-named key (`password`, `secret`, `community`, `token`, the rest of the log formatter's pattern, and any key with a keyword part such as `pre_shared_key` or `tacacsKey`), JSON held in a string as a structure, a URL password, and in command text everything after a credential keyword on the same line (`neighbor 192.0.2.1 password [redacted]`, `Password: [redacted]`, `PASSWORD=[redacted]`), the same mask execution applies to the arguments it stores on a run. Each result carries `redacted` and, when something was masked, a fixed note telling the model that `[redacted]` is not the real text; `propose_config_change` refuses a payload that contains `[redacted]`. A configuration that cannot be checked is withheld (only its metadata is sent), never sent as stored. The mask is a keyword heuristic: a secret under a key name it does not know (`pw`, `otp`), in free text with no keyword before it, or on the line after its keyword is still sent; `docs/specs/device-configuration.md` section 13 lists the limits. Any other `field_data` value of a device or port (a field not typed `password`) is sent as stored, so type every credential field as `password` in its template. When a conversation continues, its earlier tool results are masked again before they are resent, so a conversation started before the upgrade does not resend an unmasked configuration; its earlier assistant replies are resent as written (see `docs/OPERATIONS.md`, Upgrade path).
- The template editor's Suggest with AI sends the template's sections without any password field's default value.
- The reservation id is captured in the dispatcher at construction time and injected into the `list_executions_for_reservation` tool server-side. The tool's input schema does not accept a `reservation_id` argument, so the model has no way to peek into other reservations even if it tried.
- The assistant is read-only by default. When `AI_WRITE_TOOLS_ENABLED=true`, it can also propose and schedule config changes routed through the existing apply pipeline; every write is a dry-run proposal that you must confirm in the UI before any real apply runs. With the flag off, the read-only tools above are the only ones advertised, and the write tools are additionally refused at the dispatch boundary: even if a model emits a write-tool call by name, the orchestrator rejects it, so the assistant cannot write to inventory, cabling, reservations, or execution.
- When `AI_PURPOSE_CLASSIFICATION_ENABLED` and `AI_PURPOSE_INCLUDE_TRANSCRIPTS` are both on (the latter defaults on), the end-of-reservation purpose classifier resends this conversation's transcript (user and assistant turns only, never tool call arguments or results) to the same configured provider alongside the reservation's own metadata, once the reservation reaches a terminal state. See `docs/AI_PURPOSE_CLASSIFICATION.md` for the full signal list and how to opt a deployment out.

## Limits

| Setting | Default | Env var |
|---|---|---|
| Question length | 4000 chars | (hardcoded) |
| Tool iterations per request | 8 | `ASSISTANT_MAX_TOOL_ITERATIONS` |
| Per-tool-result size cap | 8000 chars (truncated above) | `ASSISTANT_TOOL_RESULT_CHAR_CAP` |
| Overall route deadline | 90 seconds | `ASSISTANT_OVERALL_DEADLINE_S` |
| Per-model-call deadline | 20 seconds | `ASSISTANT_PER_CALL_TIMEOUT_S` |
| Seed gather deadline | 30 seconds | (hardcoded) |
| Per-hop HTTP timeout | 15 seconds | (hardcoded) |
| Inventory fetch concurrency | 8 parallel device fetches | (hardcoded) |
| Conversation idle TTL | 24 hours | `ASSISTANT_CONVERSATION_TTL_HOURS` |
| Hard turn cap per conversation | 40 (user + assistant + tool messages combined; the position-0 seed counts toward the cap but is never evicted) | `ASSISTANT_MAX_TURNS` |
| History token budget per conversation | 60,000 input tokens (chars/4 estimate) | `ASSISTANT_HISTORY_TOKEN_BUDGET` |
| Per-user daily token quota | disabled (0) | `AI_DAILY_TOKEN_QUOTA` |
| Sweeper interval | 3600 seconds | `ASSISTANT_SWEEPER_INTERVAL_SECONDS` |

When the iteration cap is hit, the orchestrator makes one closing call with the same tools advertised and a tool choice of none (the history holds the turn's tool calls and results, so the tools they name stay defined, and the choice forbids another call; a call the model returns anyway is neither run nor stored), the base assistant system prompt (the documentation and write-tool sections are dropped), and a nudge ("you have exhausted your tool budget; answer with what you know"), and returns the resulting text as a normal 200 response. An endpoint may not honor that request: when it refuses it as a bad request (HTTP 400 or 422, as an Anthropic-compatible vLLM before 0.17.0 does) or ignores the none choice and answers with tool calls and no text (Ollama's OpenAI-compatible endpoint does not support `tool_choice`), the closing call makes exactly one more request, the same one with no tools and no tool choice, and its text is the answer. Any other error (401, 403, 429, 5xx, a timeout, an unreachable endpoint) is not answered by the fallback, and there is never a third request. (Each request still gets the SDK clients' own default of two retries of 408, 409, 429, 5xx and connection errors, as before; HERD sets no `max_retries`.) The tokens of every answered request count toward the turn's usage. If the closing call's reply returns no text, the turn fails with an `AIError` and answers 502, or, when a write tool already produced a side effect in the turn, the 200 `incomplete` response described under [Endpoint](#endpoint).

When either the turn cap or the token budget is exceeded, the repository evicts the oldest user+assistant pair (and any tool-result echo between them) until both bounds are satisfied. The position-0 seed message is pinned and never evicted; without it the model loses its grounding.

The per-conversation budget above is separate from the optional per-user daily quota. `AI_DAILY_TOKEN_QUOTA` (default 0, disabled) caps the input + output tokens one user can spend per UTC day across all AI features (topology generation, the assistant on both routes, template-identity suggestions, recipe drafting and refining, device plan drafting and refining, the mapping of a table's columns, the proposal of a device template, and both purpose-classification routes). When the running daily total reaches the cap, the next billable call is rejected with HTTP 429 and a `{limit, used, remaining, reset_at}` body before the provider is called; the total resets on the UTC day boundary. `GET /api/ai/quota` returns the caller's current usage. See [ENV_VARS.md](ENV_VARS.md) for the full description.

## Future iterations

- Optional cross-reservation conversation memory for users who own multiple related reservations.
