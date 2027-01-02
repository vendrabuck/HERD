# Decision: An AI Assistant for Administrators

Status: Accepted 2026-12-30. Slices 0 to 2 are built (sections 8.15 and
8.17 of `docs/specs/ai-features.md`), and of slice 3 the route that proposes the structure of a
template, the record of a confirm's steps, plans that create a template, alone or with devices
on it, and new device groups for the devices of a plan (sections 8.18 to 8.22 there), with the
page for all of it but the groups, which no page makes or shows yet. The owner decided D1 to D9 that day, all as
recommended. "What this record adds to the decisions" lists what the owner was not asked. Two
questions beside the nine were not answered; "Open questions" holds the working answer to
each. No code in this document. Tracking issue: #2589.

The statements about today's code describe main at `1bce7b39c`. A rule id names a rule of a
document under `docs/specs/`, which is the living source. Token counts are estimates.

## Context

The owner asked for an AI assistant with which administrators configure and create things.

### What an administrator does by hand today

The appendix lists the write routes that need the admin or superadmin role. Five tasks from it
are long by hand:

| # | Task | By hand today |
|---|---|---|
| 1 | Register forty devices from a list in an email or a wiki page | The Add Device page forty times, or an import file with the exact template name and field keys, then the import dialog on the Inventory page |
| 2 | Make a template for a new model, then register its devices | The template editor (fields, driver, vendor, model), then task 1 |
| 3 | Put devices in a pool and give a team access | Create a device group, add the devices, find or create the user group, add its members, add the user group to the device group |
| 4 | Add the same ports to many devices | The ports section of each device page, one device at a time (a bulk create works on one device) |
| 5 | Record the cables of a new rack | The Connections page, in its dialog for one cable or the one for many |

Tasks 1 to 3 are the usual first day of a new lab. The work in them is mostly translation: the
administrator has the facts, in some other shape than HERD wants.

### What HERD already proves

Four of HERD's AI features prepare a change, and each keeps a person between the model and
the change:

| Writer | What the model does | What the person does | Who sends the write |
|---|---|---|---|
| Topology proposal (section 8.4 of `docs/specs/ai-features.md`) | Fills one structured tool | Accepts, sets name and window, commits | ai-orchestrator, with the person's own token (AI-COMMIT-1) |
| Reservation assistant (8.5) | Reads with its tools; with write tools on, stores a configuration version and schedules a dry run | Reads the captured commands and confirms | The model's tool call stores the version and the dry run; the browser sends the confirm (AI-WRITE-3, AI-UI-11) |
| Recipe authoring (8.7) | Drafts a driver package, which HERD checks in a sandbox | Reviews and uploads a draft that passed | The browser, through the ordinary driver upload (AI-RECIPE-12, AI-UI-13) |
| Template identity (8.9) | Suggests vendor, model, part number | Saves the template | The browser, through the ordinary template save |

These parts are ready to use again:

- One tool loop, `AIClient._turn_events`, and one end for every turn, `_finish_turn`
  (AI-LOOP-1 to AI-LOOP-9, AI-TURN-11).
- One helper for a single structured answer, `AIClient._structured_call` (AI-PROV-21), with its
  own time limits: by default 300 seconds a request, and 600 for all requests of one route call.
- One judgment of whether a write landed, was refused, was never sent, or is not known:
  `outcome_of` in `services/ai-orchestrator/app/services/committer.py` (AI-COMMIT-23,
  AI-WRITE-5).
- A quota, off by default, that each billable route checks before it calls the model
  (AI-QUOTA-1, AI-QUOTA-2).
- An import for devices and for templates whose dry run is a full rehearsal through the same
  create and update functions, rolled back at the end (INV-BULK-10, INV-BULK-11, INV-BULK-18,
  `services/common/herd_common/rehearsal.py`). It refers to things by name, not by id.
- A scripted model, `infra/ai-mock/`, that the gates answer from.

### What does not fit as it is

| Fact | Where | Why it matters |
|---|---|---|
| An import row whose name exists updates that device in place, unless the import is create-only (slice 0, issue #2591); a `field_data` cell replaces the whole object | INV-BULK-8, INV-BULK-12, INV-BULK-31 | A row shown as "create" becomes an overwrite when somebody creates that name between the review and the write |
| The dry run answers create, update, or reject for each row, and no values | `RowResult` in `services/inventory/app/schemas/bulk.py` | It cannot show an administrator what an update changes |
| A device and its `No Pool` membership are stored in one transaction (since issue #2599), so a rejected row has stored no device, except when the connection is lost while that commit is under way: the row is rejected and the device may be stored | `_store_new_device` in `services/inventory/app/services/inventory_service.py`, INV-DEV-4, INV-BULK-28 | "Rejected" is still not always "not created": a row rejected for a failure of the database has to be read again. The report marks such a row only by the wording of its `reason`. |
| Inventory names one missing required field at a time, a password among them | `validate_field_data` in `services/inventory/app/services/inventory_service.py` | A rehearsal before the password is typed would refuse every row for it and hide what else is wrong |
| A new device needs a topology type, physical or cloud | INV-BULK-9, INV-DEV-6 | A list from an email does not say it |
| The device and the template import are two requests in two transactions | `services/inventory/app/routers/bulk.py` | Devices could not be rehearsed on a template that does not exist yet (they can since issue #2610, INV-BULK-32) |
| The loop asks for the reservation assistant's tools and prompt by itself | `_turn_events` in `services/ai-orchestrator/app/services/ai_client.py` | A second tool set needs both as inputs |
| The dispatcher is made for one reservation and refuses devices outside it | `ToolDispatcher` in `services/ai-orchestrator/app/services/tools.py` | An administrator's work belongs to no reservation |
| A conversation must name a reservation | `AssistantConversation` in `services/ai-orchestrator/app/models/conversation.py` | The same |
| A question holds at most 4000 characters, a reply 4096 tokens by default, and a loop call 20 seconds by default | AI-CONV-11, `services/ai-orchestrator/app/config.py` | Forty rows written out by the model are roughly 1500 to 3000 tokens, so 20 seconds is short, and fifty rows can come near the reply's limit |
| An administrator reads stored passwords in clear, a template's password default among them | `services/inventory/app/services/field_redaction.py`, AI-IDENT-5 | The administrator's token shows the service more than a user's does |
| Ports do not store who created them; a template does since issue #2621, and one stored before names nobody | INV-TPL-30, `services/inventory/app/models/port.py` | The stored rows alone cannot say who confirmed what |
| HERD has no audit log | `PLANNED_FEATURES.md`, "Audit logging" | The same |
| Cabling does not refuse a duplicate cable and does not check that a port exists | TOPO-CONN-4 | A cable write of unknown outcome cannot simply be sent again |
| A grant is stored without a check that its group or resource exists | IAM-ACL-3 | A wrong id would be stored without a word |

## The invariants

These hold whatever a slice builds.

| # | Invariant | How it is enforced | How it is tested |
|---|---|---|---|
| ADM-1 | The assistant never does what the administrator could not do themself. | Its routes use `require_admin`. Every read, rehearsal, and write goes to the ordinary route with the person's own bearer token, so the owning service judges the role again. The token is the one of the request being served and is never stored: a confirm uses the confirm's token, not the draft's. Its code never reads the internal token. | Functional: each call to another service carries the caller's bearer and no `X-Internal-Token`; a user gets 403 on every route. Unit: an AST guard refuses `internal_api_token` in the assistant's modules. Integration: a user's token against the running stack. |
| ADM-2 | Nothing is written until the person has seen the exact change and confirmed it, and what is written is what was shown. | The model has no tool that writes to another service. It can only fill a plan, which HERD stores and never changes; a refinement is a new plan. The review is drawn from the stored plan, never from the model's words. Confirm sends the fingerprint of the plan shown, and the server refuses any other. The write creates only: a name that exists by then is a refused row, never an update. A row the rehearsal refused is not sent, and the button does not count it. | Functional: with a model that calls every tool, no write reaches inventory before Confirm; a wrong fingerprint is 409; the body sent equals the rows of the stored plan that the rehearsal accepted, plus the passwords the person typed. Live PostgreSQL: two Confirms at once write once. Integration: create a planned name in between and see that device unchanged. |
| ADM-3 | Text the tools or the draft read can never cause a write by itself. | It follows from ADM-2: a hostile device name, document, or pasted line can at most change a plan, and a person reads the plan. The text is framed as untrusted data, and the review shows values as plain text and marks spaces at the ends and characters that do not show. | Functional, with a scripted model that obeys an instruction hidden in a list: a plan appears and nothing is written. Browser: a value that holds markup is shown as text. |
| ADM-4 | HERD never sends a stored or typed credential's value to the model and never takes one from it. | Password fields leave every template and device before the model sees them, by the shared rules of `services/common/herd_common/field_masking.py`. A plan that holds a value for a password field is refused, as AI-WRITE-2 does. The person types a needed password into the review; it is held in memory for the one request and is never stored or logged by ai-orchestrator. | Functional: a marked secret in a template default and in a stored device appears in no request to the model, no row of ai-orchestrator, and no log line, and the same for a typed password. |
| ADM-5 | Every write the assistant made can be traced: who confirmed, when, and what. | A record of the plan, the person, the time, and the result of each row. It is marked as confirmed before the first request is sent. | Functional: the record exists before the first write, and after a process stop in between it says that the outcome is not known. Integration: the record matches the rows stored. |
| ADM-6 | An answer that ends in failure says what was written, what was not, and what is not known. | Each row ends as created, refused with its reason, not known, or not tried. `outcome_of` judges the request; the import's report judges its rows, except that a row rejected for a failure of the database is not known until ai-orchestrator has read its name again. A device of that name counts as created by the plan only when its `created_by` is the person and it was created after the plan was marked confirmed. | Functional: each class of answer and of lost answer, and a device stored although its row was rejected. Browser: the lost answer. |

One limit of ADM-4 has to be said plainly. It covers what HERD reads and what a plan holds. It
cannot fully cover what a person types or pastes. The mask HERD has works on a keyword before a
value, and its known gaps (section 13 of `docs/specs/ai-features.md`) include a secret with no
keyword before it on its line, as in a column of a table. It also hides more than the secret:
everything from the value to the end of its line, so an address written after a password on
the same line is lost to the model. Slice 1 therefore puts a warning beside the box, runs the
text through that mask, and shows which lines it cut. Slice 2 reads a pasted table by its header
and withholds each column that looks like a credential.

## Decisions

| # | Question | Decided |
|---|---|---|
| D1 | What may it create and configure? | Inventory objects, and creating only; devices first. Access is a later slice. |
| D2 | How does a write happen? | One confirmation for a whole plan shown as a list |
| D3 | Who may use it? | Admin and superadmin, each with their own rights |
| D4 | One assistant or two? | A second assistant on the shared engine |
| D5 | Where does it live? | Its own page in the Administration menu |
| D6 | Bulk import or single-object routes? | The import where one exists, the single routes for the rest |
| D7 | Does the first slice hold a conversation? | No: describe, review, refine, confirm. The chat follows. |
| D8 | Who sends the confirmed write? | ai-orchestrator, from the stored plan, with the person's token |
| D9 | What about a password a template requires? | The person types it in the review |

### D1. What it may create and configure

**Decided: inventory objects, creating only.** Devices, then templates and device groups. It
covers the first day of a lab, and every write is a new row. Access is its own later slice.
The reason: a wrong new row costs a delete, while a wrong access row or a wrong change costs
somebody else's work or privacy.

| Kind | Gain | Cost of a wrong write that passed the review | Verdict |
|---|---|---|---|
| Devices, create | High: long lists, tedious by hand | Low. The device is new, so nobody has booked it, and it can be deleted. It joins `No Pool` (INV-DEV-4), so whoever may see that group sees it. | Slice 1 |
| Templates, create | High: the fields are the hard part of a first day | Low to medium. A template that no device or port uses can be deleted (INV-TPL-19); a wrong field is felt once devices use it. | Slice 3 |
| Device groups and their devices | Medium | Medium. Adding a device to a group changes who sees it, and takes it out of `No Pool` (INV-GRP-5). | Slice 3 |
| Ports, create | Medium | Low | Slice 6, proposed |
| Connections, create | Medium | Medium. A record that does not match the lab is noticed only when a booking uses the cable, and duplicates are not refused. | Slice 6, proposed |
| User groups, members, a pool's access, grants | Medium: few clicks, but on several pages | High. It decides which people see and use which devices and secrets. | Slice 5, with a stricter review |
| Hypervisors | Low: a lab has a few | Medium. It names a secret, by reference only. | Later |
| Changing or deleting what exists | High | High. No device or template update names the version it read, so an older view can overwrite a newer one, and the dry run shows no values. | Later, after inventory can show and check a change |
| Drivers and recipes | Covered by recipe authoring | High: it is code | Out; the page links to it |
| Secrets, API tokens, webhooks | Low | High, and the value of each is or holds a credential | Out |
| Roles, account status, directory mappings, single sign-on | Low | Very high: it can lock people out | Out |
| System settings | Medium | Very high. The config service takes no HERD token at all, only its own password (`docs/ROLES.md`, "Configuration service"), so ADM-1 could not hold. | Out |

Not taken:

- **Devices only.** It costs least, and it stops at task 1.
- **Identity and access from the start.** It covers task 3 whole, but the first release would
  carry the writes that cost most when they are wrong.
- **Everything an administrator may do.** It cannot keep ADM-1 for settings or ADM-4 for secrets
  and tokens.

### D2. How a write happens

**Decided: one confirmation for a whole plan, shown as a list.** The person sees every row with
its values, HERD's own rehearsal has marked the rows that would be refused, and one button writes
the plan. The cost is that a long list can be skimmed. Against that: at most 50 rows in slice 1,
values that all rows share shown once above the list, and a count in the button ("Create 40
devices").

A plan can half succeed, since each row of an import commits on its own (INV-BULK-7). HERD does
not roll the rest back. The list stays on the page, and each row says created, refused with
inventory's reason, not known, or not tried. A new plan can be made from the rows that were not
created. When one step needs another (devices on a new template), a failed step stops the steps
that need it, and those rows say not tried.

Not taken:

- **One confirmation for each change.** Forty devices are forty confirmations, and a person who
  presses the same button forty times stops reading.
- **Direct writes with an undo.** HERD has no undo, and a delete is not one: a device that is
  booked or cabled refuses its delete, and a group change that was seen cannot be unseen. It also
  breaks ADM-2.

### D3. Who may use it

**Decided: admin and superadmin, each with their own rights.** A user does not see the page and
gets 403. The person's own token decides every write. A request for something only a superadmin
may do, such as a role change, gets one sentence: a superadmin does this, and where. No plan is
made. This matches the owner's decision of 2026-12-12 on issue #2059 that superadmin-only entries
do not appear to an admin at all. Under D1 no superadmin-only action is in scope, so the rule only
guards what comes later.

Not taken:

- **An admin prepares a superadmin's action for a superadmin to confirm.** This is an approval
  queue, which HERD does not have, and the plan would be confirmed by somebody who did not ask
  for it.
- **Superadmin only at first.** There is exactly one superadmin per deployment (`docs/ROLES.md`),
  so almost nobody could use it.

### D4. One assistant with two tool sets, or two assistants

**Decided: a second assistant on the shared engine.** It has its own routes, prompt, tools, and
scope, on the same loop, turn end, quota, and store. The cost is a refactor: the loop has to take
its tools and prompt as inputs.

| Shared | Never shared |
|---|---|
| The provider layer and its status | The tool set. The reservation assistant never gains an admin tool. |
| The tool loop and the end of a turn | The system prompt |
| The quota, one allowance per person | The scope check: devices of a reservation there, the admin role here |
| The conversation tables, with a kind on each row and no reservation for this kind | Conversations. An id of one kind answers 404 on the other's route, and purpose classification never reads an admin conversation. |
| The masking helpers and the outcome judgment | The switch: one can be on while the other is off |

Not taken:

- **One assistant that gains admin tools.** The reservation assistant belongs to one reservation:
  its first turn reads it, only the owner may ask, and its tools refuse every device outside it.
  Each of those rules would get an exception.
- **A thirteenth service.** It would need a second copy of the provider layer, the loop, and the
  quota, against the rule in `docs/specs/CONVENTIONS.md` that there is one tool loop.

### D5. Where it lives, and what a proposed change looks like

**Decided: its own page in the Administration menu.** It has the room a list of forty rows needs,
and it becomes a card when the landing page of issue #2059 is built. The cost is one more entry in
a menu that is already long.

What the person sees of a change:

- A list, one row per object, with the name and every value. Never an id: the plan refers to a
  template, a group, or a driver by its name, and each of those names is unique in the database.
- What HERD fills in by itself, marked as such: "from the template: port 22". A password default
  is marked the same way, without its value.
- What is missing: "Password: type it here", or "this list gives no address for leaf-07".
- What the rehearsal refused, in inventory's own words, beside the row.
- What the assistant left out of the person's text, and why.
- The model's explanation in a separate place, labeled as the assistant's words.

Not taken:

- **A panel that opens beside any admin page.** A wide list does not fit in it, and every admin
  page would have to be tested with it open.
- **A "Draft with AI" button in each page's own dialog,** as the Drivers page has. It is the
  smallest change, but a plan of more than one kind of object has no home there.

### D6. The bulk import, or the single-object routes

**Decided: the import where one exists, the single routes for the rest.** Devices and templates go
through the import: it has the name lookup, one report per row, the full rehearsal, refusals
written for a person, and size limits. Device groups, access, ports, and cables go through their
own routes, most of which already take a batch. The import needs one change in inventory first: a
way to say "create only", so that an existing name is a refused row.

Proposed for long lists: the model does not write the rows at all. From slice 2 on it sees
the header and a few sample rows and answers a mapping, for example column "Mgmt IP" is the
field `ip`. HERD's own code then copies every value. That costs the same few hundred tokens
for 40 rows and for 500, and the model cannot mistype an address it never writes.

Not taken:

- **Everything through the bulk import.** It covers only devices, templates, and topologies.
- **Everything through the single-object routes.** They cover every kind, and a create whose name
  exists is refused with 409. But they have no dry run, so a plan could not be checked before it
  is confirmed, and forty devices are forty requests, each with its own lost-answer case.

### D7. Whether the first slice holds a conversation

**Decided: no; the first slice is describe, review, refine, confirm.** One box, one structured
call, one plan. "Refine" sends the plan and a remark and gets a new plan. It uses the structured
helper with its own time limits, needs no conversation store, and does not touch the reservation
assistant, so plan and confirm, the dangerous part, is built and proven alone. It cannot answer a
question such as "which templates have no device?". The chat is slice 4.

Not taken:

- **Start with the chat.** It first needs the loop, the dispatcher, and the conversation table
  changed (D4), and it adds turns to what was then a known weakness: by issue #2557 a turn held
  a database connection while the model answered, and about fifteen at once used up the pool
  (fixed since, AI-POOL-1).

### D8. Who sends the confirmed write

**Decided: ai-orchestrator, from the stored plan, with the person's token.** The topology commit
already works this way. The record is written before the first request and finished after the last,
also when the browser closes. The service that talks to the model then also holds a typed
password, in memory, for one request.

Not taken:

- **The browser, through the ordinary routes.** Recipes work this way, and a typed password would
  never pass ai-orchestrator. But a closed tab leaves a plan with no result, and "what is written
  is what was shown" would rest on code that runs in the page.
- **Inventory stores and applies plans.** The write is closest to the data, but it does not reach
  groups in auth or grants in acl, and inventory would learn about the AI.

### D9. A password the template requires

**Decided: the person types it in the review.** The placeholder is `password`. This cannot
wait: both field sets of the seeded device catalog (`seedtools/catalog.py`) have a required
password field with no default, and inventory refuses a device without it.

Not taken:

- **Refuse such a template** and send the person to the Add Device page. It would make slice 1
  useless on the seeded lab.
- **Tell the person to set a default on the template.** It stores one shared credential on the
  template to work around the assistant.

## What this record adds to the decisions

The owner was not asked about these. Each is a proposal that a slice may change without
touching D1 to D9, except the first, which needs the owner's word before slice 6.

- **Ports and cables (slice 6).** D1 names devices, templates, pools, and access. Ports are
  inventory objects; a cable is a record of cabling, not of inventory.
- **A setting, off by default,** as the write tools and recipe authoring have (AI-WRITE-1,
  AI-RECIPE-1).
- **The topology type** is picked by the person beside the template, because inventory refuses
  a new device without one (INV-BULK-9).
- **A stand-in for a password in the rehearsal.** The rehearsal runs before the password is
  typed, and inventory refuses a row whose required password is missing. The stand-in is one
  fixed text that is no credential. It is put into a copy of the rows by the function that
  builds the rehearsal's body, and nowhere else: it is not in the stored plan, and the
  confirmed body is built from the stored plan by a function that refuses a row with a needed
  password still missing. Inventory rolls the dry run back (INV-BULK-11).
- **One box per password field,** used for every row, with a way to give one row its own.
- **What is kept of the person's text:** nothing. The plan holds its rows and, for each value,
  whether the text contained it. A refinement carries those marks over and compares only the
  new values with the remark.
- **Long lists (slice 2):** up to 500 rows, and the model maps columns instead of writing rows.

## Consequences

Easier: the first day of a new lab. HERD also gets one tested way to show, confirm, and record a
change, which later features can use.

Harder:

- ai-orchestrator holds a record of writes for the first time. It needs a rule for how long.
- The import gains a second mode, and both modes need tests from then on.
- Under D4, a change of the loop has two users to keep right.
- A new kind of object costs a plan form, a review, a mock script, and evaluation prompts.

Revisit when the audit log is built: the record of ADM-5 should move there.

### Not in scope

- Changing or deleting anything that exists.
- Secrets, API tokens, webhooks, drivers, roles, account status, directory mappings, single
  sign-on, and system settings.
- Acting for another person, approval queues, scheduled plans, and plans that run without a
  person.
- Reading a file from a URL. Naming people beyond the narrow rule of AI-TOOL-17 is an open
  question for slice 5.

### Limits by decision

- A plan is not one transaction. It can end in part, and HERD says which part.
- The review shows what was true when it was made. Confirm reads the template again and refuses
  the plan when the template changed. A change after that read is refused by inventory, row by row:
  the import names the template's id and version, and inventory judges both in the transaction that
  creates each device (INV-BULK-34). The devices before the change stay.
- The rehearsal cannot judge a password that is not typed yet.
- The list can be skimmed. HERD can show a change; it cannot make a person read it.
- What a person types into the box is masked by a heuristic, not by a guarantee (ADM-4).
- A role taken away counts once the person's access token ends, 30 minutes by default, as for every
  write to a service other than auth, which also reads the role stored now.

## What has to change in today's code first

| Before | Change | Why |
|---|---|---|
| Slice 1 | Inventory's device import gains a create-only mode, in the dry run too, off by default (built as slice 0, INV-BULK-31) | ADM-2: otherwise a planned create can overwrite a device |
| Slice 1 | A rule for the new routes: end the database transaction before the model is called, with `end_read_transaction` of `services/common/herd_common/read_transaction.py` (built with slice 1, AI-PLAN-10) | Issue #2557 described the harm for assistant turns. It is fixed since, and `suggest_identity` too ends its transaction before the call (AI-POOL-1). |
| Slice 3 | The template import gains the same mode, and inventory can rehearse templates and devices together (built, INV-BULK-31 and INV-BULK-32) | Devices on a new template could not be rehearsed |
| Slice 4 | The loop takes its tools and prompt as inputs, the dispatcher takes a scope, and a conversation may have no reservation | D4 |
| Slice 4 | Issues #2557 (fixed since, AI-POOL-1), #2558, and #1951 | A chat adds turns to the pool; a person who leaves loses the conversation and with it the way to the plan; a second tool set makes the changed-tools case more common |
| Slice 6 | A rule for a cable write whose answer was lost | Sending it again would store each cable twice |
| Any change to an existing row | Device and template updates name the version they were read from, and the rehearsal shows old and new values | Otherwise an older view can overwrite a newer one |

Issue #2559, a turn that wrote and could not be saved, does not apply here, because no turn of this
assistant writes to another service.

## The plan in slices

Each slice is usable alone; slice 0 serves a script that must not overwrite a device, and no
page. Each ships with its tests, its specification rules, and, where a page changes, its
manual page.

### Slice 0: the import can create only

Inventory's device import takes a flag that turns a row whose name exists into a refused row. No
page changes, and nothing changes for a caller that does not send it.

| Level | What it runs |
|---|---|
| Unit | The row decision for a new name, an existing one, one repeated in the file, and one that differs by a space at the end |
| Functional | Dry run and commit through the real route: equal reports, the stored device unchanged |
| Integration | The running stack, in `tests/integration/test_bulk_import_export.py`; a race of two creates of one name on live PostgreSQL |
| Load | None of its own. The flag adds no query. |
| Browser | None. No page sends it yet. The tests of the import dialog must stay green. |

### Slice 1: devices from a description

The smallest useful slice. On a new Administration page a person picks an existing device template
and the topology type, describes or pastes up to 50 devices, and presses Draft. HERD shows the
plan with its rehearsal. The rehearsal runs before any password is typed, so it carries a fixed
stand-in for each password still to be typed; the stand-in goes into a dry run only. When the
rehearsal gets no answer, or is refused whole (the person's token can run out while the model
works), no plan is stored: the route answers an error that says so, and the tokens are
booked. The person types passwords, refines or confirms, and reads the result of each row.
The page lists their earlier plans.

| Level | What it runs |
|---|---|
| Unit | The plan's shape, its fingerprint, the masking, the password refusal, and the row outcomes. On the page: the list, the count in the button, shared values, characters that do not show. |
| Functional | The new routes on the real app with a scripted provider and a stand-in for inventory: ADM-1 to ADM-6, the quota refusal, the switch off, one plan confirmed twice. Two Confirms at once on live PostgreSQL. |
| Integration | A running stack answered by the mock, with a new forced-tool script that builds a plan from the request: draft, confirm, read the devices back, then the case where a name was taken in between |
| Load | One new user class in `tests/load/locustfile.py`: confirm a plan of 50 rows beside ordinary inventory reads, with a p95 budget, and 30 drafts at once against a slowed mock beside a quota read, to prove that no connection is held. Model cost is not a load test: the mock reports made-up token counts. The estimate is 2000 to 4000 tokens in and 1500 to 3000 out for 40 rows, booked to the person's quota. |
| Browser | Playwright: draft, type a password, confirm, find the devices on the Inventory page; a refused row; a lost answer; the page absent for a user |

The new page also touches fixed lists that tests pin: the key set of `GET /api/ai/status`
(AI-PROV-5), the four places of an admin route (`docs/specs/CONVENTIONS.md`), the route table of
the smoke pass (`tests/e2e/smoke_routes.py`), the settings wiring, and the contract snapshots.

### Slice 2: long lists

A pasted table or a CSV file, up to 500 rows. HERD parses it, withholds columns that look like
credentials, and asks the model for the column mapping only. The review shows the mapping first,
then the rows.

| Level | What it runs |
|---|---|
| Unit | The header rules, the withheld columns, and the copy of every value by the mapping |
| Functional | The slice 1 cases on a parsed list; no withheld column in any request to the model |
| Integration | A CSV of 500 rows on the running stack, answered by a mock script that gives a mapping |
| Load | A confirm of 500 rows |
| Browser | Upload, read the mapping, confirm |

The uploads ai-orchestrator reads today do not include `.csv` (`SUPPORTED_EXTENSIONS` in
`services/ai-orchestrator/app/services/extractor.py`).

### Slice 3: templates, and pools

A new template with its fields; a template and its devices in one plan; a new device group and the
devices in it.

| Level | What it runs |
|---|---|
| Unit | The order of a plan's steps and which steps a failed one stops |
| Functional | The create-only template import; a plan of two kinds through the real routes |
| Integration | A template and its devices on the running stack, and a failed step that stops the steps after it |
| Load | A confirm of a template with 50 devices |
| Browser | The review of a plan with two kinds of object |

### Slice 4: the conversation

A chat with read tools over templates, devices, groups, and drivers, a documentation lookup, and
one more tool that files a plan for review.

| Level | What it runs |
|---|---|
| Unit | The loop with two tool sets; the scope of each dispatcher |
| Functional | A conversation of one kind answers 404 on the other's route; no tool of the chat writes to another service |
| Integration | A mock script that reads, then files a plan, then a confirm |
| Load | Chat turns beside reservation-assistant turns, for the shared pool and quota |
| Browser | A chat that ends in a confirmed plan; leaving and coming back |

### Slice 5: access

User groups and members, a pool's access, and grants. The review names who gains what: "the 12
members of Firewall Team will see these 8 devices". This slice needs its own short design note
first, because it names people.

| Level | What it runs |
|---|---|
| Unit | The sentence of who gains what, from the groups read |
| Functional | A group or resource that does not exist is refused by the plan, since acl stores it (IAM-ACL-3) |
| Integration | A member sees the devices after the confirm, and not before |
| Load | A confirm that adds many members, beside device list reads |
| Browser | The stricter review |

### Slice 6: ports and cables

Proposed; the owner has not decided it.

Ports on many devices, and the cables of a rack, checked against the ports that exist and the
cables already recorded.

| Level | What it runs |
|---|---|
| Unit | The check of a cable against the ports and the cables recorded |
| Functional | A duplicate and an unknown port are refused by the plan, since cabling stores both (TOPO-CONN-4) |
| Integration | Ports and cables on the running stack; a lost answer that is settled without a second cable |
| Load | A confirm of a full rack |
| Browser | The review of ports and cables |

### How a real model's choices are judged

No gate judges a model, and this feature does not change that. Two existing opt-in ways grow:

- `make test-integration-ai` gets a few marked tests of whole journeys on a stack with a real
  provider. On the mock they skip.
- `make ai-eval` gets a second suite beside topology generation. Section 8.13 of
  `docs/specs/ai-features.md` puts scoring the other AI features out of scope today. About 30
  fixed inputs, each with the plan it should give: clean lists, messy lists, lists with a missing
  address, two devices of one name, a request that is out of scope, a list with a password column,
  and a list that carries an instruction. It reports rates and never fails on one: rows exactly
  right, values the text does not contain, rows dropped without a word, passwords asked for
  instead of guessed, and instructions followed.

"Values the text does not contain" is the number to watch. An invented address passes every check
HERD has, and only the person reading the list would catch it. The review therefore also marks each
value that does not occur in the person's own text.

## Open questions

The first two were put to the owner beside D1 to D9 and not answered. The working answer stands
until the owner decides; it is not a decision.

1. How long are plans kept? Working answer: an unconfirmed plan 24 hours, a confirmed one until
   the audit log exists.
2. May one administrator read another's plans? Working answer: the results of confirmed plans
   yes, open drafts no. (A recipe draft can be read by any admin, AI-RECIPE-11.)
3. How well do self-hosted models fill a plan of 40 rows? Not measured. The evaluation suite of
   slice 1 answers it, and slice 2 may have to move forward.
4. Should the assistant suggest names, or only use names it was given? Proposed: a pattern the
   person states ("leaf-01 to leaf-40") is expanded, and nothing is invented.
5. In slice 5, may the assistant name the members of a group? AI-TOOL-17 keeps names of people
   narrow, and the owner may reverse it.
6. Does the feature belong before or after 1.0? This record does not say.

## Appendix: the write routes that need admin or superadmin

This is the state of 2026-12-30, kept because D1 was judged on it; it is not maintained. The
specifications under `docs/specs/` and `docs/ROLES.md` are the living source. Paths are as the
gateway serves them. "Admin" means admin or superadmin.

| Service | Route | Role | Can the change be seen before it is made? |
|---|---|---|---|
| Inventory (`/api/inventory`) | `POST /devices` | Admin | Through the import's dry run |
| | `PUT /devices/{device_id}` | Admin | The import's dry run says "update", with no values |
| | `DELETE /devices/{device_id}` | Admin | No; refused while booked or cabled |
| | `POST /devices/import`, `POST /templates/import` | Admin | Yes, `dry_run=true` |
| | `POST /templates` | Admin | Through the import's dry run |
| | `PUT /templates/{template_id}` | Admin | The import's dry run says "update", with no values |
| | `DELETE /templates/{template_id}` | Admin | No; refused while a device or port uses it |
| | `POST /devices/{device_id}/ports`, `POST /devices/{device_id}/ports/bulk` | Admin | No |
| | `PUT /ports/{port_id}`, `DELETE /ports/{port_id}` | Admin | No |
| | `POST /device-groups`, `PUT /device-groups/{group_id}`, `DELETE /device-groups/{group_id}` | Admin | No |
| | `POST /device-groups/{group_id}/devices/bulk`, `POST /device-groups/{group_id}/devices/bulk-remove` | Admin | No |
| | `POST /device-groups/{group_id}/permissions/bulk`, `POST /device-groups/{group_id}/permissions/bulk-remove` | Admin | No |
| | `POST /drivers`, `PUT /drivers/{driver_id}`, `PUT /drivers/{driver_id}/file`, `DELETE /drivers/{driver_id}` | Admin | No |
| | `POST /hypervisors`, `PUT /hypervisors/{hypervisor_id}`, `DELETE /hypervisors/{hypervisor_id}` | Admin | No |
| Identity (`/api/auth`) | `PUT /users/{user_id}/role` | Superadmin | No |
| | `POST /users/{user_id}/activate`, `POST /users/{user_id}/deactivate` | Admin | No |
| | `PATCH /users/{user_id}/profile` | Admin, for another person's account | No |
| | `POST /groups`, `PUT /groups/{group_id}`, `DELETE /groups/{group_id}` | Admin | No |
| | `POST /groups/{group_id}/members`, `POST /groups/{group_id}/members/bulk`, `POST /groups/{group_id}/members/bulk-remove`, `DELETE /groups/{group_id}/members/{user_id}` | Admin | No |
| | `POST /admin/ldap-sync/mappings`, `DELETE /admin/ldap-sync/mappings/{mapping_id}`, `POST /admin/ldap-sync/run` | Admin | No |
| | `POST /tokens`, `DELETE /tokens/{token_id}` | Admin; a new token's role and account no higher than the caller's role | No |
| | `POST /admin/federated-identities/rewrite-issuer` | Superadmin | Yes, `dry_run` |
| | `PUT /users/{user_id}/federated-identity` | Superadmin | No |
| Access (`/api/acl`) | `POST /grants`, `DELETE /grants/{grant_id}` | Admin | No |
| Cabling (`/api/cabling`) | `POST /connections`, `POST /connections/bulk`, `DELETE /connections/{connection_id}` | Admin | No |
| | `PATCH /connections/{connection_id}` (sharing) | Admin | Yes, the page shows the chain and the request names it back |
| Secrets (`/api/secrets`) | `POST /secrets`, `PUT /secrets/{secret_id}`, `DELETE /secrets/{secret_id}`, `POST /keys/rotate` | Admin | No |
| Integration (`/api/v1`) | `POST /webhooks`, `PATCH /webhooks/{webhook_id}`, `DELETE /webhooks/{webhook_id}` | Admin | No |
| Execution (`/api/execution`) | `POST /runs/{run_id}/retry`, `POST /reservations/{reservation_id}/wiring/redrive-pinned-releases`, `POST /reservations/{reservation_id}/wiring/{layer}/{row_id}/settle` | Admin | No |
| Reservations (`/api/reservations`) | `POST /admin/purpose-review/{reservation_id}/accept`, `POST /admin/purpose-review/{reservation_id}/dismiss`, `POST /admin/purpose-review/{reservation_id}/classify` | Admin | The suggestion is shown |
| | `POST /admin/purpose/backfill` | Admin | No |
| AI (`/api/ai`) | `POST /recipes/draft`, `POST /recipes/draft/{draft_id}/refine`, `POST /templates/suggest-identity` | Admin | They change no lab object |
| Config (`/api/config`) | `POST /change-password`, `PUT /settings`, `POST /apply` | No HERD role: the configuration password | No |

Routes that a regular user may also call on their own objects (reservations, topologies, topology
templates, a device's configuration versions and apply jobs) are not listed, although an admin may
use many of them on everybody's. The notifications and user-profile services have no write route
that needs an admin.
