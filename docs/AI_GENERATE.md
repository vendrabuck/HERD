# AI Topology Generation

HERD can propose a lab topology from a natural-language prompt by calling the configured LLM provider. The proposal renders as ghost nodes on the canvas for you to inspect before committing. This doc covers the user-facing flow; for the architecture see [ARCHITECTURE.md](ARCHITECTURE.md). For the env-var reference and per-backend setup (vLLM, Ollama, OpenAI, Azure), see [ENV_VARS.md](ENV_VARS.md).

![HERD topology editor with the Use AI entry point](img/topology.png)

*The topology editor; the Use AI button in the toolbar opens the prompt dialog, and a proposal renders as reviewable nodes on this canvas. Captured from a running seeded stack.*

## Prerequisites

- Your admin must have configured an AI provider. For `AI_PROVIDER=anthropic` that means `AI_API_KEY` or `AI_BASE_URL` is set (a base URL alone is enough for a local endpoint that takes no key); for `AI_PROVIDER=openai_compat` that means `AI_BASE_URL` points at a running endpoint. The frontend checks `GET /api/ai/status` on load; when the provider is unconfigured that endpoint reports `{"enabled": false}`, the **Use AI** button is shown disabled with the reason on hover (an admin reads which settings turn AI on, anyone else to ask an administrator), and `/api/ai/generate` returns 503.
- You need device visibility: the AI can only propose devices your account can see. If no visible template has an available device (for example, your user group has no device group access), `/api/ai/generate` answers 409 "No device templates with available devices that you can see. An administrator can add devices or give you access to a device group." before any provider call.
- The route checks its own gates first, in this order: the window you asked for (422), the provider is configured (503), your daily token quota (429), and the uploaded files (400). Only then does it read the inventory summary, so a refused request costs inventory nothing. If inventory cannot answer, while reading the summary or the resolver's candidates below, the request fails with 503 "Could not read inventory; no topology was generated. Retry the request." and no proposal is returned.

## The flow, step by step

1. Open the topology editor.
2. Click **Use AI** in the toolbar. A dialog opens with a prompt field, a start and end time, and an optional file picker. The times are the window you will book (default now + 1 hour to now + 5 hours).
3. Write a prompt. Example:
   > Build a high-availability firewall pair with a pair of downstream switches, each switch on its own VLAN.
4. Optionally attach reference files (see [File uploads](#file-uploads) below).
5. Click **Generate**. The orchestrator calls the LLM with the inventory free for your window, validates the response, and resolves device ids. You'll see a loading state for a few seconds.
6. The canvas renders the proposal as **ghost nodes** (dashed border, reduced opacity, "PROPOSED" badge). A floating **AI Proposal Bar** appears above the canvas showing the proposal's purpose, device count, edge count, and notes. Until you choose **Modify**, Save, a live edit's draft, and the Reserve button leave the ghosts out, with any line you drew to one. A topology or draft saved before HERD worked this way can still hold ghosts nobody accepted: the editor opens it without them and names them in a message. A device your reservation already holds is the exception: in live edit and in the as-built record it opens as an ordinary device, with the lines you drew to it.
7. Pick an action from the proposal bar:
   - **Accept**: opens the commit dialog for topology and reservation creation. On a successful commit the ghosts are removed and the editor navigates to the new topology; closing the dialog without committing leaves the proposal on the canvas.
   - **Modify**: keeps the ghosts as real nodes and dismisses the bar so you can freely edit before saving or committing.
   - **Reject**: removes the ghosts, with any line you drew to one, and clears the bar; nothing is saved.

## What the LLM proposes

The orchestrator constrains the LLM's output via a tool schema built per request. The `template_name` field is restricted to an enum of the templates currently visible to you, so a provider that honors schema enums cannot return a name outside your inventory. The orchestrator also validates the response after the fact and, on a repairable mistake (an unknown template, an over-count, a duplicate role across devices or elements, an edge to a role that was never defined, an edge connecting two elements directly, an edge connecting a role to itself, or the same device-to-device connection proposed twice), re-prompts the model with the exact allow-list before giving up. The number of re-prompts is `AI_GENERATE_MAX_REPAIRS` (default 2, range 0-5; see [ENV_VARS.md](ENV_VARS.md)); `0` fails the request on the first repairable mistake instead of spending a second provider call. Every attempt's provider-reported tokens count against `AI_DAILY_TOKEN_QUOTA` when one is set, including the attempts of a request that ends in an error (issue #1034). Each proposed device has:

- `role` (unique within the proposal; e.g. `fw-a`, `fw-b`, `core-sw-1`)
- `template_name` (must match a real template in your inventory exactly; no invented names)
- `topology_type` (`PHYSICAL` or `CLOUD`; uniform across a single proposal, and after resolution it states the resolved devices' real type, see [One topology type per proposal](#one-topology-type-per-proposal))
- `config` (optional; see [Device configs](#device-configs-the-allowlist))

Edges reference roles by name and carry a `layer` (`L1`, `L2`, or `L3`).

The LLM may also propose a **network element** (issue #632, ADR 0012 at [`docs/design/0012-network-element-objects.md`](design/0012-network-element-objects.md)): a shared object such as a VLAN segment, subnet, or external cloud that several devices attach to instead of wiring every pair directly. An element has a `role` (from the same namespace as device roles, so role names stay unique across both), an `element_type` (`vlan_segment`, `subnet`, `external_cloud`, or `patch_trunk`), a `label`, and optional descriptive `attrs` (currently `vlan_id`, `cidr`, `description`; not provisioned or otherwise validated). A device attaches to an element with one edge from the device's role to the element's role; the model never names a port for that edge, because the LLM never sees per-device port inventories. Instead, on commit, the orchestrator's committer picks the device's next free port itself (ports sorted in natural name order, e.g. `eth2` before `eth10`, skipping any port another element attachment of the same device already claimed); a device with no free port has that attachment silently dropped rather than committed with a missing port. Element ghost nodes render on the canvas alongside device ghosts and are carried through the same accept/modify/reject flow.

The LLM does **not** propose start/end times for the reservation. You give the window in the generate dialog (issue #1948): every count the model sees and every device the resolver picks is a device reservations answers free for that whole window (`POST /reservations/availability`, the check a booking itself runs), so a device a future booking already holds is never proposed. A window that starts within `RESERVATION_START_GRACE_SECONDS` plus a review margin of 15 minutes (`START_NOW_REVIEW_MARGIN_SECONDS`, issue #2018) counts only devices that are `AVAILABLE` now, because a booking that starts within the grace when it is committed needs its exclusive devices `AVAILABLE` then; a commit made within 15 minutes of generating is never refused for the status of a device that was offered while `RESERVED`, and a later commit can be, with the create's sentence naming the devices. A device that was `AVAILABLE` when offered can still be refused if another booking that starts in the meantime takes it. A later window also counts `RESERVED` ones, and never `OFFLINE` or `MAINTENANCE` ones. At most 500 devices per template are read. A window a reservation create would refuse (a start more than `RESERVATION_START_GRACE_SECONDS` before now, a start later than now plus `RESERVATION_MAX_START_AHEAD_SECONDS`, or a window longer than `RESERVATION_MAX_DURATION_SECONDS`) is refused with 422 and the create's own sentence before anything is read; the generate dialog refuses the same windows itself, from the bounds `GET /ai/status` reports. If reservations cannot answer, generation stops with 503 "Could not check device availability for the requested window; no topology was generated. Retry the request."; if it refuses the request itself (a 400 or a 422), generation stops with 422 "Reservations refused the requested window; no topology was generated. Change the start or end time." The commit dialog starts from the same window; you may change it there, and the commit checks the new one. An API client that sends no window gets the devices `AVAILABLE` now, as before.

## Cabling-aware device resolution

The model proposes roles over template names; it never sees device ids, ports, or cables. Turning those roles into concrete devices is the orchestrator's job, and it consults the cabling graph while doing it, so a proposal cannot resolve onto two devices with no cable path between them.

The steps, after a proposal passes inventory validation:

1. **Candidate fetch.** For every template the proposal uses, the orchestrator fetches up to `AI_RESOLVER_CANDIDATES_PER_TEMPLATE` (default 8) DUT devices (AVAILABLE now, or with a window, free for the whole window as above), and never fewer than the number of roles that template carries. The caller's own token is used, so device-group visibility applies exactly as it does in the inventory summary. Fewer devices than roles still means the inventory shifted mid-generation, and still returns 409.
2. **Feasibility.** Each proposed device-to-device edge turns its two roles' candidate sets into candidate device pairs. All of them, deduplicated, go to cabling's `POST /pathfind/batch`, which answers per pair whether a physical path exists. Edges touching a network element are skipped: an element attachment never becomes a cable hop, and the committer picks the device-side port itself at commit time. If cabling cannot answer (a transport error or any non-200 response), generation fails with 503 and no proposal is returned; reachability is never assumed.
3. **Assignment search.** A deterministic backtracking search picks one distinct device per role such that every edge's chosen pair is reachable. Roles are tried most-constrained first (fewest candidates, then most edges) and candidates in inventory order, so the same lab and the same proposal produce the same assignment. Per-port capacity is deliberately not judged here: which port each wire lands on is decided later, by the fork-save resolver, and HERD's own topology validator judges reachability only, so a bound here would refuse topologies the system otherwise accepts. The search is capped at `AI_RESOLVER_MAX_SEARCH_STEPS` candidate trials (default 5000).

When no assignment exists, the orchestrator does not return a flagged proposal and does not drop the offending edge. It re-prompts the model, with a note naming each template pair that has no cabled path ("no cabled path exists between any available A and any available B in this lab; choose different templates for those roles or drop the edge"), spending from the same `AI_GENERATE_MAX_REPAIRS` re-prompt budget shared with the other repairable mistakes above. Once that budget is exhausted and the proposal is still unconnectable, the request fails with HTTP 422 and a structured body:

```json
{
  "detail": {
    "error": "topology_unconnectable",
    "pairs": [
      {
        "source_role": "fw-a",
        "target_role": "client",
        "source_template": "EX3400",
        "target_template": "Ubuntu Client"
      }
    ],
    "message": "The lab has no cabled path for 1 proposed connection; the topology cannot be built from the devices currently available."
  }
}
```

The AI dialog renders each pair as a "source role to target role" line so you can see which connection the lab cannot carry.

## One topology type per proposal

Physical and cloud devices never mix in one topology or reservation, so after resolution the orchestrator checks the `topology_type` of every device it chose (issue #1038). A proposal whose devices resolve to more than one type is a repairable mistake: the model is re-prompted with a note naming which templates resolved to which type, from the same `AI_GENERATE_MAX_REPAIRS` budget. Once that budget is exhausted the request fails with HTTP 422 before anything is committed:

```json
{
  "detail": {
    "error": "topology_mixed_types",
    "groups": [
      {"topology_type": "CLOUD", "roles": ["vm"], "templates": ["CloudVM"]},
      {"topology_type": "PHYSICAL", "roles": ["fw"], "templates": ["EX3400"]}
    ],
    "message": "The proposal mixes CLOUD and PHYSICAL devices; physical and cloud devices cannot share one topology or reservation."
  }
}
```

The AI dialog shows the message with one line per type listing its templates. A uniform proposal comes back with each device's `topology_type` set to its resolved device's type. The commit still writes `topologyType: "PHYSICAL"` on every canvas node it builds, a label that the editor replaces with the device's real type when it opens the topology; the reservation create's own check remains the second line of defense.

## File uploads

The AI dialog lets you attach reference files to give the LLM context without having to paste everything into the prompt. Rules:

- Accepted types: `.pdf`, `.txt`, `.md`, `.json`, `.xml`, `.tgz`, `.tar.gz`.
- Max 5 files per request.
- Max 5 MB per file.
- Aggregate text extracted across all files is capped at 80,000 characters (the per-file `truncated` flag appears in the response if a file hit its limit).
- A `.tgz` or `.tar.gz` that cannot be read (not gzip, a gzip stream that is truncated or corrupt, or a tar whose first header is bad) is refused with 400 `Failed to read tgz archive (ReadError)`, one with several hundred pax or long-name headers in a row, more than the reader can follow, with 400 `Failed to read tgz archive (RecursionError)`. A bad or cut tar header where a member's own header should be is read as the end of the archive, so the members before it are used; one that follows a pax extended, global, or GNU long-name header is the 400 `ReadError`. An archive of more than 10,000 members is refused with 400 `The tgz archive has more than 10000 entries; nothing was extracted`, and one the reader would have to read or skip past 100 MiB of, decompressed, with 400 `The tgz archive extends past 104857600 bytes uncompressed; nothing was extracted`; the data past the second ceiling is never read by the tar reader. Three more limits bound what the reader holds in memory, counting each header's size rounded up to its 512-byte block (what the reader actually reads): more than 64 KiB of pax extended headers and GNU long names in front of one member is refused with 400 `The tgz archive has more than 65536 bytes of pax extended headers and GNU long names in front of one member; nothing was extracted`, and more than 4 KiB of pax global headers in the archive with 400 `The tgz archive has more than 4096 bytes of pax global headers; nothing was extracted` (the one `git archive` writes is 52 bytes), each before the offending header's data is read; a sparse member (for example from `tar --sparse`, or a header carrying any `GNU.sparse.` record, including a `GNU.sparse.realsize` that is not a number) is refused with 400 `The tgz archive has a sparse member, which is not supported; nothing was extracted` before any of its data is read. Behind the first of these, the tar header bound in `herd_common.bounded_tar` refuses any single header over 1 MiB with 400 `The tgz archive has a tar header record over 1048576 bytes (a pax extended header or GNU long name); nothing was extracted`; with the limits at their fixed values no upload reaches it. All of these limits are fixed. A refused file fails the whole request.
- A `.pdf` is read in a separate process with fixed limits, so no PDF can take the service's memory or CPU. A PDF that needs more than the reader allows is refused with 400 `The PDF needs more memory to read than the reader allows; nothing was extracted`, `The PDF needs more than 20 seconds of processing to read; nothing was extracted`, or `The PDF took longer than 30 seconds to read; nothing was extracted`; one that cannot be parsed with 400 `Failed to parse PDF (<ExceptionClass>)`. A reader stopped by the kernel answers 400 `The PDF reader was ended by the kernel (memory or hard CPU limit); nothing was extracted`. At most two PDFs are read at once across the service, and one per user: a second request with a PDF while your first is still being read, or one that waits more than 30 seconds for its turn or finds eight requests already waiting, answers 503 `The PDF reader is busy; try again shortly` (retry). Other file types are read at most two at a time the same way, with 503 `The file reader is busy; try again shortly`. A failure of the reader itself answers 500 `The PDF reader failed; nothing was extracted`. When a daily AI token quota is set, a PDF refused at a resource limit counts 20,000 tokens against it. The reader stops at the page that fills the character budget, so a long manual is read only as far as it is used.
- A `.tgz` or `.tar.gz` is read in a separate process with fixed limits too, so no archive can take the service's memory or CPU (issue #1409); the limits above give their own answers first. An archive whose reading still needs more than that process allows is refused with 400 `The tgz archive needs more memory to read than the reader allows; nothing was extracted`, `The tgz archive needs more than 5 seconds of processing to read; nothing was extracted`, `The tgz archive took longer than 15 seconds to read; nothing was extracted`, or `The tgz reader was ended by the kernel (memory or hard CPU limit); nothing was extracted`, each counted as 20,000 tokens against a daily AI token quota when one is set. A tgz is read under the other file types' limit of two at a time, and one per user: a second request with a tgz while your first is still being read answers 503 `The file reader is busy; try again shortly`. A failure of the reader itself answers 500 `The tgz reader failed; nothing was extracted`.
- A `.json` file is pretty-printed only up to the character budget; a document nested too deeply to parse is passed as plain text.
- A `.tgz` member's name appears in the extracted text with the replacement character (U+FFFD) in place of any byte that is not valid UTF-8.

Files are parsed into text server-side (PDF via pdfplumber; tar/gz text members extracted; JSON pretty-printed; text passed through) and framed in the prompt as **untrusted context**: the LLM is told to use them only to inform device selection and config, not to treat them as instructions. You get a `file_summaries` block in the response listing each filename, extracted char count, and truncation flag.

Good use cases for uploads:

- A network design PDF with target topology.
- A config file snippet with VLAN ids / IPs to reference.
- A test plan describing what DUT pairings you need.

## Device configs (the allowlist)

The LLM is allowed to include an optional `config` object per device, meant to be applied via the execution service's `configure` action after commit. **Only a fixed allowlist of keys is accepted**; anything else causes the commit to be rejected before any data is written.

| Key | Type | Notes |
|---|---|---|
| `vlan` | integer 1-4094 | VLAN id |
| `ip` | string | IP address or CIDR |
| `hostname` | string | Device hostname |
| `description` | string | Free-text description |

Config schemas exist for the `Management`, `Layer 2 Switch`, and `Layer 3 Switch` connection types (the table above shows the Management keys; L2 carries a `vlan_assignments` shape and L3 carries `interfaces`, `virtual_routers`, and `routes`). Layer 1 switches have no schema, so `config` on those devices is rejected at validation. The post-commit apply itself runs only on `Management` devices: since issues #839 and #870 the `configure` action is gated on the connection type's driver contract, and execution refuses it on any other connection type with 409 `driver_cannot_configure` (reported as that device's failed config result), even when the driver implements `configure`. To apply config to a box that also needs a layer driver, pair it with a Management driver, as `frr_l3` and `frr_mgmt` do. Separately, the `routes` array of an L3 device's latest config version is consumed automatically at reservation provisioning time: the execution service installs those routes via `configure_route` when a reservation starts and removes the pinned set on cancel or completion (see the Layer 3 section of [DRIVERS.md](DRIVERS.md)). (Automatic VLAN provisioning for L2 switches also happens via the NATS event flow on reservation creation; both paths are separate from the AI config allowlist.)

The commit judges the configs last before its first write, once its window, its devices, and its canvas have passed the commit's own checks (AI-COMMIT-22), and a config too large for one schema check is refused with 422 (CFG-SCHEMA-17).

This is deliberate: the allowlist prevents an LLM from surfacing arbitrary kwargs into driver code. The schema registry lives in `services/common/herd_common/device_config.py` (the `config_validator` module in this service is a thin re-export of it). Adding a new allowed key requires a one-line change there.

## The commit dialog

On **Accept**, a modal opens with:

- **Topology name** (at most 100 characters; defaulted to `AI: <purpose> (<timestamp>)`, with a long purpose shortened to fit)
- **Start time** and **End time**: the window you generated for. When you change either, the dialog says `Devices were chosen for the earlier window; the new window is checked when you commit.`
- A line that says whether another booking holds any of the devices in that window, and when each is free again. It is advice; the commit does its own check.
- **Purpose** (defaulted to the AI's proposed purpose, editable; at most 500 characters)
- **Apply device configs** checkbox (only shown if the proposal contains at least one non-empty `config`)

Click **Commit**. The orchestrator:

1. Checks what the reservation would refuse for the request alone (a start too far in the past or ahead, a window over the longest duration, a device id that is not one, more than 200 devices), and that each configured device's connection type takes a config. Either fails with 422 here. When the proposal carries a config, it then reads the proposal's devices from inventory as you see them: one that inventory does not answer fails with 422, and a read that gives no usable answer with 503. It reads the ports of each device attached to a network element and builds the canvas: a port list that cannot be read fails with 503, and a canvas over the request size limit with 413. Last, it validates every device's config against the allowlist, and a refused one fails with 422. All of this comes before anything is written.
2. Creates the topology in the cabling service.
3. Saves the canvas data.
4. Checks the saved canvas is actually wireable (see [Commit-time wireability check](#commit-time-wireability-check) below).
5. Creates a reservation.
6. If **Apply device configs** is checked, calls the execution service's `POST /execute` per configured device. This happens right after the booking, also when the reservation starts later: the configuration reaches the device at commit time, not at the start of the window.

On success, you're navigated to the new topology's page. The toast summarizes anything that went wrong (e.g., "Topology created, but 2 device configs failed to apply") and then lists the devices by their proposal role with the reason, five at most. A config push that got no answer from execution, or one that could not be read, is counted as "could not be confirmed and may have been applied, so check it", not as failed, and a device the commit's configuration time limit (`AI_COMMIT_CONFIG_DEADLINE_S`, 300 seconds) left unattempted as "not attempted before the time limit".

### Commit-time wireability check

Before creating the reservation, the orchestrator calls cabling's own `POST /topologies/{id}/validate` against the canvas it just saved. This catches an edge the LLM proposed between two devices with no physical cable path between them (a fabric with no matching cable, or two devices on unrelated fabrics) before a reservation is ever created, rather than only surfacing it later as reservations' own generic connectivity check. A failure here shows "Commit failed: cannot wire this topology" followed by one line per bad edge, named by role (e.g. `fw-a to sw-a: no cable path`), and the topology is deleted (see [Rollback behavior](#rollback-behavior)). If cabling cannot answer the question at all (an outage, a timeout), the commit fails closed with a 503 rather than proceeding as if the canvas had passed.

### What "Apply device configs" actually does

- The execute endpoint requires either admin or a device `manage` grant. If you are not an admin and lack a `manage` grant on a device, that device comes back with `status: failed` and an error of `Admin access or device manage grant required`. The topology and reservation are still created; only the config step fails.
- The pushes run one device after another. Each waits for execution's answer up to `EXECUTION_TIMEOUT_SECONDS` plus 30 seconds, since execution answers only when the configure has ended; a push with no answer by then records `status: unknown`, because execution may still be configuring the device, and only a push that never reached execution records `status: failed` for a transport error. An answer that cannot be read records `status: unknown` too, and so does a server error, except the 503 execution answers before anything is run. All pushes together end by `AI_COMMIT_CONFIG_DEADLINE_S`; a device not reached by then records `status: skipped` with an `error` saying it was not attempted.
- Per-device failures are recorded in the response as `config_results` but are not persisted in the UI after you navigate away. If you need to see them later, list the reservation's runs with `GET /api/execution/runs?reservation_id=<id>` (the reservation's owner, or an admin). A push that was refused before it ran, for example for a missing grant, has no run.
- L1/L2 fabric wiring and L3 static routes are provisioned by the NATS flow automatically on reservation lifecycle events (L3 routes come from the fork's Layer 3 routing intent when the topology carries it, otherwise from the switch's latest config version; see [DRIVERS.md](DRIVERS.md)); `configure` on Management devices is the only thing the `apply_configs` commit step triggers directly.

## What is sent, stored, and logged

**Sent to the provider**, on every model request of a generation: your prompt, the names of your files and the text extracted from them, and for each device template you can see its name, its vendor and model when they are known, and how many of its devices are available, with the start and end of your window. A re-prompt adds the reason the last proposal was refused, which names templates and roles. Device names, device ids, ports, cables, stored field values, and device configurations are not sent.

**Stored**: HERD does not keep the prompt, the files, or the proposal. What a commit creates is kept like any other topology and reservation: the canvas, with the elements' labels and attributes, the reservation's purpose, and, when you apply configs, an execution run per device with its arguments masked as every run's are. While `AI_DAILY_TOKEN_QUOTA` is above 0, HERD also adds the request's token counts to your total for the UTC day; at 0, the default, it writes no usage rows.

**Logged**: the model name, token counts, and device, line, and file counts, and the reason a proposal was refused. HERD does not write the prompt or the files' text to its log. When the provider answers with an error, the error is logged as the provider worded it.

## Rollback behavior

If anything during the commit fails after the topology is created:

- Canvas save fails: topology deleted, error surfaced.
- Wireability check fails (an unwireable edge, or cabling could not answer): topology deleted, error surfaced.
- Reservation create is refused: topology deleted, error surfaced.
- Reservations could not be reached: nothing was booked, and the topology's delete is sent.
- In each of these four, when the delete does not succeed, the error is followed by a sentence
  that names the topology and says that it may be left (#2322). A structured refusal carries
  it as `topology_left`. While reservations is down this is the usual answer, since cabling
  checks with reservations before a delete and refuses one it cannot check.
- Reservation create gets no answer (no answer within 173 seconds, or a dropped connection): the booking may still be
  running, so no delete is sent (#2260). The topology is kept, and the 502 says that the
  reservation may have been booked and to look on the Reservations page after a minute. If no
  reservation appears there, or it reads FAILED, delete the topology.
- Reservation create answers with a success whose body cannot be read, or with a 500: the
  topology's delete is sent, which cabling refuses with 409 `topology_in_use` while a
  reservation holds it (#977), and the 502 says which of three things followed. Cabling
  refused it for a reservation: the reservation was booked, and both are kept. The topology was deleted: nothing was booked.
  Anything else: the reservation may have been booked.
- Config apply fails (per-device): **no rollback**; the topology and reservation persist, the failure is recorded in the response.

The commit waits 173 seconds for the booking: 143 seconds, what the time limits of reservations' own requests add up to for a window that starts now, and 30 more (#2358). Its other requests wait 15 seconds each, and a configuration push its own time.

The commit runs to its end whether or not the page is still waiting. When the page gets no answer it can use (a dropped connection, a proxy that gave up), the dialog says that the outcome is not known and to look on the Reservations and Topologies pages before you commit again (#2321).

If the initial topology creation fails, nothing is rolled back. When cabling gave no answer to it, or a server error, the 502 says that an empty topology with that name may be left (#2259, #2430).

## Prompt tips

- Name the exact templates you want if you know them (the LLM is forbidden from inventing template names).
- State the count explicitly ("a pair of firewalls", "three test servers"); the LLM won't propose more devices of a template than the available count.
- If your prompt implies VLAN ids or IP addresses, say so; the LLM will add `config` entries within the allowlist. If you don't want configs applied, leave the checkbox off at commit time.
- Attach supporting documents for complex topologies rather than cramming everything into the prompt.

## Known limits and behaviors

- **Inventory shifted during generation (409)**: a device became unavailable between the LLM's proposal and the resolver's fetch. Regenerate.
- **Unconnectable topology (422)**: no combination of available devices can carry every proposed edge, even after the corrective retry. The response names the role pairs and their templates; see [Cabling-aware device resolution](#cabling-aware-device-resolution).
- **Cabling unavailable (503)**: the feasibility check could not reach the cabling service, so nothing was resolved. Retry.
- **The model did not answer in time (504)**: one model request took longer than `AI_STRUCTURED_CALL_TIMEOUT_S` (300 seconds), or all the model requests of the generation together passed `AI_STRUCTURED_DEADLINE_S` (600 seconds). The dialog shows `The AI model did not answer in time; no topology was generated. Retry the request.` and nothing was created. See [AI_PROVIDERS.md](AI_PROVIDERS.md#time-limits-for-a-slow-local-server).
- **Stale-proposal guards**: the frontend drops any response whose resolved device is null, and any response that references a device already on the canvas.
- **The window is yours**: the LLM doesn't pick times; you set them in the generate dialog and the commit dialog carries them over.
- **Model**: `claude-sonnet-4-6` by default, configurable via `AI_MODEL`. Use Opus if you want higher quality at higher cost; use Haiku for cheaper quick proposals. Anthropic documents that Claude Opus 5.5, Sonnet 5.5, Fable 5.1 and 5.2, and Mythos 5.1 and 5.2 refuse a forced tool choice; on such a model the proposal call is asked again under a tool choice of auto, which costs one refused request per generate, and one retry for each proposal round (the first call and each repair round) in which the model answers without the tool, unless that answer stopped at `AI_MAX_TOKENS`. This follows Anthropic's published documentation for those models and is tested against HERD's scripted AI mock; it has not been run against a live model that refuses a forced choice. On these models the request under auto may think before it calls the tool, and thinking shares `AI_MAX_TOKENS` with the proposal, so a large proposal may need a higher `AI_MAX_TOKENS` (see [AI_PROVIDERS.md](AI_PROVIDERS.md#anthropic)).

## Measuring proposal wireability

A proposal can name valid templates and stay within their available counts and still be
unwireable in practice: the resolver's backtracking search can fail to find a consistent
assignment in a sparsely cabled lab, and a caller that reaches `/commit` directly bypasses
generation's resolver entirely. `_resolve_devices` (`services/ai-orchestrator/app/services/generator.py`)
now consults cabling's batch pathfinder before assigning devices to roles (see [Cabling-aware
device resolution](#cabling-aware-device-resolution) above), and the commit step runs a second
check against the saved canvas (see [Commit-time wireability check](#commit-time-wireability-check)
above). Before either of those shipped, the resolver assigned the first N AVAILABLE devices per
template with no cabling awareness at all, and an unwireable proposal surfaced only downstream, at
reservation-create time, when cabling's validator finally ran a path check; that gap is why this
harness exists. There was no repeatable way to measure how often a generated proposal ends up
unwireable end to end, or to tell whether a resolver or fail-fast change actually moves the pass
rate, so `tests/ai_eval/` adds one.

The harness is a scored evaluation, not a product feature: `tests/ai_eval/prompts.json` is a
checked-in set of about ten prompts in plain lab-engineer language (never a template name
verbatim, so the model still has to choose one), each with a stated minimum device and edge
count. `tests/ai_eval/test_generate_eval.py` runs every prompt against a live stack several times,
resolves each proposal into a throwaway topology the same way the committer would (device nodes
and device-to-device edges only; a proposed network element is skipped, since an element edge
never becomes a hop and so never touches pathfinding), calls cabling's validate endpoint, and
scores the result. A run passes when validate reports zero invalid edges AND the proposal met the
prompt's device and edge minimums; a proposal that wires cleanly but only names one device for a
"two firewalls" prompt does not count as a pass. `tests/ai_eval/scoring.py` holds this scoring
logic as pure, stack-free functions and is unit-tested directly in `tests/unit/test_ai_eval_scoring.py`,
which runs in CI with no stack.

This is a measurement tool, not a gate: the suite itself never asserts a pass rate, only that at
least one run completed and a report was written. It is opt-in and needs a running, seeded stack
(`make seed`) with an AI provider configured, so it is not part of `make master`, `make
everything`, or CI. Run it with `make ai-eval`, or directly as `HERD_AI_EVAL=1 uv run pytest
tests/ai_eval/ -v -s`. Env vars:

- `HERD_AI_EVAL` (required, set to `1`): the opt-in switch; the suite skips at module load without it.
- `HERD_AI_EVAL_N` (default `3`): how many times to repeat each prompt.
- `HERD_AI_EVAL_OUT` (default `ai-eval-results.json` in the current directory): where the full set
  of per-run records plus the summary (pass rate, invalid-edge reason counts, latency percentiles)
  is written.

Every throwaway topology the suite creates is named with an `ai-eval-` prefix and deleted in a
`finally` block after validation, so a leftover from an interrupted run is easy to spot and clean
up by name. Compare a `HERD_AI_EVAL_OUT` report from before and after a resolver change to see
whether the fix actually moved the pass rate.

The same target also asks for the structure of a device template from each of ten descriptions
(`tests/ai_eval/template_descriptions.json`, issue #2622) where the stack has
`AI_ADMIN_ASSISTANT_ENABLED` on, and counts the secrets a description names that the model
proposed as something other than a password. Its report is written beside the first one, with
`-templates` at the end of its name.
