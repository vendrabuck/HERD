# Integration specification

| | |
|---|---|
| Area prefix | `INTEG` (used in rule identifiers, for example `INTEG-HOOK-1`) |
| Last full review | 2026-10-08 |
| Owning services | integration (`services/integration/`: the `/api/v1` facade, webhook subscriptions, the webhook delivery consumer); notifications (`services/notifications/`: the notification consumer, in-app notifications, the preferences proxy, the outbound channels); the bell and the Settings page in `frontend/` |
| Other services involved | reservations (every facade call, the lifecycle events, the active-holder lookup), execution (the device health events), secrets (the webhook signing keys, issue #1106), auth (the admin list and user contact lookups, API token exchange), user-profile (stored notification preferences), NATS JetStream, external webhook receivers, an SMTP server, a chat incoming webhook |
| Design records | none; the facade and webhooks shipped under issue #33, the health webhooks under issue #831, the notification channels under issue #40 (see `FEATURES.md`) |
| Related guides | [EXTERNAL_API.md](../EXTERNAL_API.md), [api/v1-openapi.json](../api/v1-openapi.json), [ARCHITECTURE.md](../ARCHITECTURE.md) (NATS JetStream, Versioned `/api/v1` reservation facade, Outbound webhook consumer), [USER_GUIDE.md](../USER_GUIDE.md), [ENV_VARS.md](../ENV_VARS.md), [OPERATIONS.md](../OPERATIONS.md) (inspecting the NATS DLQ), [ROLES.md](../ROLES.md) |

This document depends on four others. Every reservation rule the facade reaches (who may
create, list, view, cancel, release, and read wiring status, and every error those routes
answer) is specified in `reservations.md` (section 5, rules RES-CREATE-1 to RES-CREATE-20,
RES-LIST-1 to RES-LIST-9, RES-VIEW-1, RES-VIEW-2, RES-CANCEL-1 to RES-CANCEL-5,
RES-RELEASE-1 to RES-RELEASE-4, RES-FORK-4, RES-FORK-18); the facade adds only what it
does to the request and the answer. The lifecycle events this area consumes, their
payload keys, and when they are staged are owned by `reservations.md` (section 6, rule
RES-EVENT-1). Token verification and the admin gate are the shared rules IAM-CLAIM-1 to
IAM-CLAIM-3 and the machine-token exchange is IAM-APITOK-1 to IAM-APITOK-11, all in
`identity-and-access.md`. The shared JetStream transport (the outbox relay, the
`ensure_consumer` and `ensure_stream_exists` helpers, the heartbeat helper, the NAK delay
schedule, the `HERD_DLQ` stream, and the health events execution publishes) belongs to
`operations-and-observability.md`; this document states only how the two consumers here
are configured and what they do with each message.

## 1. Purpose

Two audiences outside the web interface need HERD's reservations. Automation (CI
pipelines, test harnesses) reserves and releases devices through a small, frozen HTTP
API under `/api/v1`, and external systems learn about reservation and device health
changes from signed webhooks instead of polling. People learn about the same changes
from a notification bell in the app and, if they opt in, by email, a shared chat
channel, or an instance-level webhook. This area does not let automation reach any
reservation feature beyond create, list, view, cancel, release, and wiring status, does
not offer bidirectional chat, and keeps no per-user channel credentials.

## 2. Actors and permissions

The endpoint matrix is in [ROLES.md](../ROLES.md); it does not yet list this area's
routes (#1080). Rules beyond role are numbered in section 8.

| Actor | May | May not |
|---|---|---|
| User | Call every `/api/v1/reservations` route with their own access token or an exchanged API token (INTEG-FACADE-1); read, mark read, and delete their own notifications (INTEG-INAPP-2); read and change their own notification preferences (INTEG-PREFS-1) | Register, read, or delete a webhook (INTEG-HOOK-1); see another user's notifications; reach any reservation route the facade does not expose (INTEG-FACADE-11) |
| Admin | Everything a user may; register, list, read, pause, resume, and delete webhook subscriptions and read their delivery ledgers, through the API or the Webhooks page (INTEG-HOOK-1, INTEG-HOOK-9, INTEG-UI-6); receive every device health notification (INTEG-HEALTH-1) | Change a subscription's URL, event names, or secret (INTEG-HOOK-9) |
| Superadmin | Same as admin | Same as admin |
| Another service (internal token) | Nothing: neither service serves an internal route | |
| External receiver | Receive signed POSTs for the event names a subscription lists (INTEG-HOOK-11, INTEG-HOOK-12) | Call anything back; the delivery is one-way |

## 3. Concepts and data

| Concept | Meaning | Owner | Stored in |
|---|---|---|---|
| v1 facade | The routes under `/api/v1/reservations`, a thin translation in front of reservations with its own frozen request and response models | integration | no storage; `V1ReservationRequest`, `V1ReservationResponse`, `V1ReservationList` in `services/integration/app/schemas/reservation.py` |
| Contract version | The fixed `1.0.0` in the facade's OpenAPI `info.version`; not the product version | integration | `services/integration/app/main.py` |
| Published contract | The hand-maintained OpenAPI document external clients read | integration | `docs/api/v1-openapi.json` |
| Contract snapshot | The method, path, and schema-signature record the contract test compares against | tests | `tests/contract/snapshots/v1.json` |
| Webhook subscription | An admin-registered target URL, the event names it wants, the id of its HMAC signing key in the secrets service (`signing_key_id`, bare, no foreign key; never the key), an `is_active` flag, the creator's user id (bare, no foreign key), and `delete_started_at`, set when a delete began and kept until a delete finishes (INTEG-HOOK-25) | integration | `webhook_subscriptions` (`WebhookSubscription` in `services/integration/app/models/webhook.py`) |
| Webhook signing key | The shared HMAC key a receiver verifies deliveries with, stored as a secret named `webhook-signing-key-<subscription id>` whose data is `{"hmac_key": <key>}`, managed by the integration service (`managed_by` `integration`, OPS-SECRET-20) | secrets (stored), integration (writes, reads, deletes) | the secrets service's encrypted store (`operations-and-observability.md`) |
| Delivery ledger row | One row per (subscription, source event): status, attempts, last response status, last error text, timestamps. It is the redelivery dedupe record and the dead-letter record | integration | `webhook_deliveries` (`WebhookDelivery`), unique on `(subscription_id, event_id)`, foreign key to the subscription with `ON DELETE CASCADE` |
| Event id | The producer-stamped `event_id` in an event payload, else the JetStream `<stream>:<sequence>`; the idempotency key both services use | the producing service; read here | the event payload |
| Notification | One in-app message for one user: event name, title, body, a copy of the event payload, read time | notifications | `notifications` (`Notification` in `services/notifications/app/models/notification.py`), partial unique on `(user_id, dedupe_key)` where the key is not null |
| Outbound claim | A record that an email, chat, or webhook-channel send for (channel, user, event id) was claimed | notifications | `outbound_deliveries` (`OutboundDelivery` in `services/notifications/app/models/outbound_delivery.py`) |
| Notification preferences | Per-user channel toggles (`in_app`, `email`, `chat`, `webhook`) and per-event toggles | user-profile (stored), notifications (defaults and merge) | user-profile `extras.notifications` |

## 4. State model

Two small state machines live in this area. The rules the tables cite are in section 8.

**Statuses of a delivery ledger row.**

- `delivered`: a POST for this (subscription, event) answered 2xx. Never written again.
- `dead`: every attempt of the last delivery failed.
- `failed`: the destination was not allowed when the delivery was due (INTEG-HOOK-23),
  or the signing key could not be used (INTEG-HOOK-27); nothing was POSTed.

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | `delivered` | webhook consumer (`deliver_one`) | an attempt answered 2xx | nothing | INTEG-HOOK-13 |
| (none) | `dead` | webhook consumer (`deliver_one`) | every attempt failed | nothing | INTEG-HOOK-14 |
| (none) | `failed` | webhook consumer (`deliver_one`) | the destination is not allowed, or the signing key is gone or cannot be read | nothing | INTEG-HOOK-23, INTEG-HOOK-27 |
| `dead` or `failed` | `delivered`, `dead`, or `failed` | a redelivered or republished event (`deliver_one`) | none | nothing | INTEG-HOOK-15, INTEG-HOOK-23, INTEG-HOOK-27 |
| `delivered` | anything | nothing | none | nothing | INTEG-HOOK-17 |

**States of a webhook subscription.** Live (`delete_started_at` null; active or paused by
`is_active`, INTEG-HOOK-9), delete pending (`delete_started_at` set; it is left out of
every event whose targets are loaded after the mark commits, it cannot be resumed, and its
signing key may or may not still exist), and gone. A row is never gone while its key may
still exist, and nothing makes a row live again once a delete has begun, so a delete never
leaves a subscription that goes on receiving events without its key: only a fan-out that
loaded its targets before the mark committed still finishes, and records `signing key not
found` (INTEG-HOOK-27) when the key is already gone (INTEG-HOOK-25).

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | live, active | `POST /webhooks` | the key was stored | nothing | INTEG-HOOK-24 |
| live | delete pending | `DELETE /webhooks/{id}`, its first write | the row has a `signing_key_id` | nothing | INTEG-HOOK-25 |
| live or delete pending | gone | `DELETE /webhooks/{id}`, its last write | the secrets service answered 204 or its own `Secret not found`, or the row has no `signing_key_id` | nothing | INTEG-HOOK-25 |

**Statuses of a notification.** Unread (`read_at` null) and read (`read_at` set).

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | unread | in-app dispatch | no row for (user, event id) | nothing | INTEG-INAPP-1 |
| unread | read | `PATCH /notifications/{id}/read`, `POST /notifications/read-all` | the caller owns the row | nothing | INTEG-INAPP-6, INTEG-INAPP-8 |
| read | read, `read_at` unchanged | `PATCH /notifications/{id}/read` | the caller owns the row | nothing | INTEG-INAPP-7 |
| unread or read | deleted | `DELETE /notifications/{id}` | the caller owns the row | nothing | INTEG-INAPP-9 |

**Concurrency.** The unique indexes are the arbiters. A second ledger insert for the same
(subscription, event) loses on `uq_webhook_delivery_subscription_event` (INTEG-HOOK-16);
a second notification for the same (user, event id) loses on
`uq_notifications_user_dedupe` (INTEG-INAPP-1); a second outbound claim loses on
`uq_outbound_channel_user_dedupe` (INTEG-OUT-3). No row lock is taken.

## 5. API surface

Integration's routes are served under `/api/v1` (Traefik strips the prefix);
notifications' routes under `/api/notifications`. Paths below are as the gateway sees
them.

| Method | Path | Who may call | Success | Rules |
|---|---|---|---|---|
| POST | `/api/v1/reservations` | any valid access token; reservations decides the rest | 201 | INTEG-FACADE-1 to INTEG-FACADE-5, INTEG-FACADE-12 to INTEG-FACADE-14, INTEG-FACADE-16 |
| GET | `/api/v1/reservations` | any valid access token | 200 | INTEG-FACADE-1, INTEG-FACADE-2, INTEG-FACADE-5 to INTEG-FACADE-7, INTEG-FACADE-12 to INTEG-FACADE-14, INTEG-FACADE-16 |
| GET | `/api/v1/reservations/{reservation_id}` | any valid access token | 200 | INTEG-FACADE-1, INTEG-FACADE-2, INTEG-FACADE-5, INTEG-FACADE-12 to INTEG-FACADE-16 |
| DELETE | `/api/v1/reservations/{reservation_id}` | any valid access token | 204 | INTEG-FACADE-1, INTEG-FACADE-2, INTEG-FACADE-8, INTEG-FACADE-12 to INTEG-FACADE-15 |
| PUT | `/api/v1/reservations/{reservation_id}/release` | any valid access token | 200 | INTEG-FACADE-1, INTEG-FACADE-2, INTEG-FACADE-5, INTEG-FACADE-9, INTEG-FACADE-12 to INTEG-FACADE-16 |
| GET | `/api/v1/reservations/{reservation_id}/wiring-status` | any valid access token | 200 | INTEG-FACADE-1, INTEG-FACADE-2, INTEG-FACADE-10, INTEG-FACADE-12 to INTEG-FACADE-16 |
| POST | `/api/v1/webhooks` | admin or superadmin | 201 | INTEG-HOOK-1 to INTEG-HOOK-5, INTEG-HOOK-24 |
| GET | `/api/v1/webhooks` | admin or superadmin | 200 | INTEG-HOOK-1, INTEG-HOOK-6 |
| GET | `/api/v1/webhooks/{webhook_id}` | admin or superadmin | 200 | INTEG-HOOK-1, INTEG-HOOK-6 |
| PATCH | `/api/v1/webhooks/{webhook_id}` | admin or superadmin | 200 | INTEG-HOOK-1, INTEG-HOOK-9, INTEG-HOOK-26 |
| DELETE | `/api/v1/webhooks/{webhook_id}` | admin or superadmin | 204 | INTEG-HOOK-1, INTEG-HOOK-7, INTEG-HOOK-8, INTEG-HOOK-25 |
| GET | `/api/v1/webhooks/{webhook_id}/deliveries` | admin or superadmin | 200 | INTEG-HOOK-1, INTEG-HOOK-10 |
| GET | `/api/v1/version` | anyone | 200 | INTEG-VERSION-2 |
| GET | `/api/v1/health` | anyone | 200 | INTEG-VERSION-3 |
| POST | `/webhooks/echo` (in-network, `http://integration:8000`) | a caller inside the stack network, only when the test sink is enabled; through the gateway it is 403 | 200 | INTEG-SINK-1, INTEG-SINK-2 |
| GET | `/api/v1/webhooks/echo/hits?event_id` | admin or superadmin, only when the test sink is enabled | 200 | INTEG-SINK-1, INTEG-SINK-3 |
| GET | `/api/notifications/notifications?limit&offset&unread_only` | any valid access token, own rows | 200 | INTEG-INAPP-2 to INTEG-INAPP-4 |
| GET | `/api/notifications/notifications/unread-count` | any valid access token, own rows | 200 | INTEG-INAPP-2, INTEG-INAPP-5 |
| PATCH | `/api/notifications/notifications/{notification_id}/read` | the row's owner | 200 | INTEG-INAPP-2, INTEG-INAPP-6, INTEG-INAPP-7 |
| POST | `/api/notifications/notifications/read-all` | any valid access token, own rows | 200 | INTEG-INAPP-2, INTEG-INAPP-8 |
| DELETE | `/api/notifications/notifications/{notification_id}` | the row's owner | 204 | INTEG-INAPP-2, INTEG-INAPP-9 |
| GET | `/api/notifications/notifications/preferences` | any valid access token, own preferences | 200 | INTEG-PREFS-1 to INTEG-PREFS-3 |
| PUT | `/api/notifications/notifications/preferences` | any valid access token, own preferences | 200 | INTEG-PREFS-3 to INTEG-PREFS-5 |

## 6. Events

This area publishes no NATS event. A webhook delivery is an outbound HTTP POST, not an
event (section 8.3). Dead-letter copies go to the four subjects below, retained by the
`HERD_DLQ` stream that execution creates (`provisioning-and-wiring.md`, WIRE-CONSUME-13).

| Subject | Producer | Staged when | Consumers | Payload keys | Rules |
|---|---|---|---|---|---|
| `herd.reservations.dlq.integration` | integration | a reservations-stream message is poison or exhausted its deliveries | none (operator inspection) | the original message bytes | INTEG-CONSUME-7, INTEG-CONSUME-8 |
| `herd.health.dlq.integration` | integration | the same, on the health stream | none | the original message bytes | INTEG-CONSUME-7, INTEG-CONSUME-8 |
| `herd.reservations.dlq.notifications` | notifications | the same, reservations stream | none | the original message bytes | INTEG-NCONSUME-7, INTEG-NCONSUME-8 |
| `herd.health.dlq.notifications` | notifications | the same, health stream | none | the original message bytes | INTEG-NCONSUME-7, INTEG-NCONSUME-8 |

### Events consumed

| Subject | Published by | Consumer | What this area does | Rules |
|---|---|---|---|---|
| `herd.reservations.*` (every reservation event) | reservations | integration (`integration-webhooks-consumer`) | POSTs the message to every active subscription listing its `event` name | INTEG-CONSUME-1, INTEG-HOOK-11 to INTEG-HOOK-23, INTEG-HOOK-27 |
| `herd.health.status_changed` (`device.health_transition`) | execution | integration (`integration-webhooks-health-consumer`) | the same | INTEG-CONSUME-1, INTEG-HOOK-11 |
| `herd.reservations.created`, `updated`, `cancelled`, `completed`, `failed`, `expiring_soon`, `wiring_refused`, `wiring_unblocked` | reservations | notifications (`notifications-consumer`) | one notification to the reservation's owner, on each channel they enabled | INTEG-ROUTE-1, INTEG-ROUTE-3 to INTEG-ROUTE-6, INTEG-ROUTE-8, INTEG-ROUTE-9, INTEG-PREFS-9, INTEG-PREFS-11 |
| `herd.reservations.provision_requested`, `wiring_changed` | reservations | notifications | nothing; acked | INTEG-ROUTE-2 |
| `herd.health.status_changed` (`device.health_transition`) | execution | notifications (`notifications-health-consumer`) | one notification to every admin and every active holder of the device | INTEG-HEALTH-1 to INTEG-HEALTH-7 |

Only the seven event names in `KNOWN_EVENT_TYPES` can be subscribed (INTEG-HOOK-3), so a
`provision_requested`, `wiring_refused`, `wiring_unblocked`, or `wiring_changed` message
reaches the webhook consumer and is delivered to no one. `reservation.wiring_refused` and
`reservation.wiring_unblocked` are not public events by decision: each tells one owner
about their own reservation, the way the in-app bell does, and a user who wants them
outside HERD turns on their own outbound channels (INTEG-PREFS-9).

## 7. Internal API

None. Neither service serves a route to another service. The routes they call are in
section 10.

## 8. Features

### 8.1 Versioned reservation facade

**What it does.** A pipeline holding an access token (a user's, or one exchanged from an
API token) can reserve devices, list and read its reservations, cancel or release one,
and read what wiring HERD applied, through a small API whose shape does not change when
the web interface's API does.

**Surfaces.** The six `/api/v1/reservations` routes (section 5),
`services/integration/app/routers/reservations.py`; the frozen models in
`services/integration/app/schemas/reservation.py`; the published contract
`docs/api/v1-openapi.json`.

**Rules.**

- **INTEG-FACADE-1.** Every facade route needs a bearer access token verified locally
  (IAM-CLAIM-1 in `identity-and-access.md`); no header answers 401 `Not authenticated`
  with `WWW-Authenticate: Bearer`, an invalid token 401. The facade checks no role. The
  token is verified with the algorithm the `ALGORITHM` setting names (HS256 when it is
  unset), on the facade and the webhook routes alike: a token signed with another
  algorithm under the same key is 401 `Could not validate credentials`. \
  Enforced in: `services/integration/app/routers/reservations.py` (`get_current_user_payload`, `bearer_scheme`); `services/integration/app/routers/webhooks.py` (`_get_current_user_payload`); `services/integration/app/config.py` (`algorithm`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_missing_jwt_is_rejected`, `test_invalid_jwt_is_401`, `test_wiring_status_requires_jwt`, `test_the_configured_algorithm_is_the_one_accepted`); `tests/integration/test_v1_facade.py` (`test_v1_requires_authentication`)
- **INTEG-FACADE-2.** The facade forwards the caller's own bearer token to reservations,
  never an internal token, so ownership, visibility, and every reservation rule are
  decided there as for an interactive user; an exchanged API token works the same way. \
  Enforced in: `services/integration/app/routers/reservations.py` (`_forward`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_create_forwards_jwt_and_translated_body`); `tests/integration/test_v1_facade.py` (`test_v1_reserve_status_list_release`, `test_machine_principal_reserves_via_token_exchange`)
- **INTEG-FACADE-3.** A create sends reservations exactly `device_ids`, `start_time`,
  `end_time`, `purpose`, `topology_id`, `topology_revision`, and `purpose_category` (null
  when omitted), and answers 201 with the v1 view of the created reservation. The 409 of a
  topology that is not at the revision named (RES-TOPO-7) is relayed like any other
  (INTEG-FACADE-12). `start_time` and `end_time`
  are forwarded naming the instant the caller wrote, a value with no offset still without
  one, so reservations judges them under its own rule (RES-CREATE-20: no offset means UTC). \
  Enforced in: `services/integration/app/routers/reservations.py` (`create_reservation`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_create_forwards_jwt_and_translated_body`, `test_create_forwards_and_returns_purpose_category`, `test_create_purpose_category_defaults_to_none`, `test_create_forwards_the_instant_the_caller_wrote_in_every_form`, `test_a_create_forwards_the_topology_id_as_given_or_null`, `test_a_create_forwards_the_topology_revision_as_given_or_null`, `test_a_topology_not_as_seen_is_relayed_whole`); `tests/integration/test_reservation_lifecycle.py` (`test_a_start_now_with_no_offset_is_booked_as_utc`)
- **INTEG-FACADE-4.** The facade validates its own request body before any upstream call:
  `device_ids` holds 1 to 200 UUIDs, `start_time` and `end_time` are required datetimes,
  `purpose` is at most 2000 characters, `topology_revision` is a whole number from 0 to
  2147483647; a failure is 422 with the
  `{"detail": [{type, loc, msg}]}` envelope, each item exactly those keys (the shared
  handler, OPS-VALID-1 in `operations-and-observability.md`). Until issue #1455 each item
  also carried FastAPI's optional `input` and sometimes `ctx`; removing them within v1
  is by decision, a security fix recorded in [EXTERNAL_API.md](../EXTERNAL_API.md)
  (Versioning and deprecation policy): neither key was ever required, and `input`
  echoed the submitted body. A body holding a lone surrogate anywhere (a field, an
  unknown key) is the same envelope with exactly one `string_unicode` item at
  `["body"]` (the shared body check, OPS-VALID-6), and nothing is forwarded: before issue #1459 the
  facade passed it on, httpx could not encode the forwarded body, and the facade
  answered 500. \
  Enforced in: `services/integration/app/schemas/reservation.py` (`V1ReservationRequest`); `services/common/herd_common/validation_errors.py` (`RefuseLoneSurrogates`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_validation_error_envelope_shape`, `test_a_lone_surrogate_in_a_facade_body_is_refused_before_the_upstream`, `test_a_create_on_the_edge_of_its_bounds_is_forwarded`, `test_a_create_one_past_its_bounds_is_refused_before_any_forward`, `test_a_topology_revision_no_topology_can_have_is_not_forwarded`); `tests/integration/test_purpose_category_flow.py` (`test_a_lone_surrogate_in_a_facade_create_is_a_422_not_a_500`)
- **INTEG-FACADE-5.** Every reservation in a facade answer carries exactly `id`, `status`
  (a plain string, not an enumeration), `device_ids`, `topology_id`, `start_time`,
  `end_time`, `created_at`, and `purpose_category`; every other field reservations
  returns is dropped. \
  Enforced in: `services/integration/app/routers/reservations.py` (`_to_v1`); `services/integration/app/schemas/reservation.py` (`V1ReservationResponse`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_list_maps_to_v1_paginated`, `test_get_status_maps`, `test_every_reservation_answer_carries_the_upstream_topology_id`)
- **INTEG-FACADE-6.** The list forwards only `skip` (at least 0, default 0) and `limit`
  (1 to 500, default 50); any other query parameter, including every list filter
  reservations accepts, is ignored. By decision; see issue #959 and the docstring of
  `test_list_does_not_pass_through_internal_filters`. \
  Enforced in: `services/integration/app/routers/reservations.py` (`list_reservations`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_list_does_not_pass_through_internal_filters`, `test_the_list_forwards_skip_and_limit_inside_their_bounds`, `test_the_list_refuses_skip_and_limit_outside_their_bounds`)
- **INTEG-FACADE-7.** The list answers `{items, total, skip, limit}` with `total`,
  `skip`, and `limit` taken from reservations' answer, falling back to the caller's own
  `skip` and `limit`, and to a `total` of 0, when reservations omits them. One that is
  present is used only when it is a JSON integer at or above 0 (`is_page_total`, issue
  #1990): a boolean, a string, a number with a fraction or an exponent (`5.0`
  included), a negative number, or null is INTEG-FACADE-16's 503, never a count the
  facade made up. \
  Enforced in: `services/integration/app/routers/reservations.py` (`list_reservations`, `_v1_list`); `services/integration/app/schemas/reservation.py` (`V1ReservationList`); `services/common/herd_common/upstream_body.py` (`is_page_total`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_list_maps_to_v1_paginated`, `test_list_does_not_pass_through_internal_filters`, `test_the_list_falls_back_to_zero_and_the_callers_paging_when_upstream_omits_them`, `test_a_list_count_that_is_not_a_json_integer_at_or_above_zero_answers_the_503`, `test_a_list_count_at_or_above_zero_is_answered_as_sent`, `test_v1_list_refuses_each_count_and_keeps_the_fallbacks`)
- **INTEG-FACADE-8.** A cancel forwards to reservations' `DELETE /{id}` and answers 204
  with no body and no `content-type` header. \
  Enforced in: `services/integration/app/routers/reservations.py` (`cancel_reservation`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_cancel_returns_204`, `test_a_cancel_answers_204_with_no_body_and_no_content_type`, `test_every_route_answers_an_upstream_error_with_its_status_and_detail`)
- **INTEG-FACADE-9.** A release forwards to reservations' `PUT /{id}/release` and answers
  the v1 view of the released reservation. \
  Enforced in: `services/integration/app/routers/reservations.py` (`release_reservation`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_release_maps`, `test_every_route_answers_an_upstream_error_with_its_status_and_detail`); `tests/integration/test_v1_facade.py` (`test_v1_reserve_status_list_release`)
- **INTEG-FACADE-10.** The wiring status answer is relayed verbatim, not frozen into a
  v1 model, because its shape is owned by reservations and execution and grows
  additively. By decision; see the docstring of `get_reservation_wiring_status`. \
  Enforced in: `services/integration/app/routers/reservations.py` (`get_reservation_wiring_status`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_wiring_status_relays_layered_payload_verbatim`, `test_every_route_answers_an_upstream_error_with_its_status_and_detail`)
- **INTEG-FACADE-11.** The facade exposes no other reservation route: no edit, no
  purpose-category change, no fork, no dynamic requests, and no manual wiring retry. By
  decision for the retry; see the docstring of `get_reservation_wiring_status`. \
  Enforced in: `services/integration/app/main.py` (`reservations_router`) \
  Pinned by: `tests/contract/test_openapi_schema.py` (`test_openapi_signature_matches_snapshot`)
- **INTEG-FACADE-12.** An upstream answer that is not 2xx is answered with the same
  status, and its `detail` is the upstream JSON `detail` when the body is an object that
  has one and can be relayed (INTEG-FACADE-13). An unknown `purpose_category` is relayed as reservations' string detail
  `Unknown purpose_category; allowed: <list>`, which does not hold the submitted value
  (RES-PURPOSE-1 in `reservations.md`). \
  Enforced in: `services/integration/app/routers/reservations.py` (`_propagate_if_error`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_upstream_error_is_propagated`, `test_an_unknown_purpose_category_relays_the_detail_without_the_value`, `test_every_route_answers_an_upstream_error_with_its_status_and_detail`); `tests/integration/test_v1_facade.py` (`test_v1_propagates_not_found`); `tests/integration/test_purpose_category_flow.py` (`test_purpose_category_unknown_value_rejected_through_facade`)
- **INTEG-FACADE-13.** When the upstream error body is JSON without a `detail` key, the
  whole body becomes the `detail`. A body the facade cannot relay keeps the upstream
  status with the fixed `detail` `Upstream error`, never the body's text and never a 500
  (issue #2033; a body that is not JSON was relayed as its raw text before). Such a
  body is empty, not JSON, not UTF-8, holds `NaN`, `Infinity`, or a lone surrogate, or
  nests deeper than `JSON_OBJECT_MAX_DEPTH` (63) levels, itself being level 1; it is
  logged at WARNING with action `v1_reservations_error_body_unusable` and the helper's
  reason code alone (`not_json`, `too_deep`). \
  Enforced in: `services/integration/app/routers/reservations.py` (`_propagate_if_error`, `UPSTREAM_ERROR_DETAIL`); `services/common/herd_common/upstream_body.py` (`read_relayed_body`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_every_route_answers_an_upstream_error_with_its_status_and_detail`, `test_every_route_answers_an_error_body_it_cannot_relay_with_the_fixed_detail`, `test_an_error_body_at_the_bound_is_relayed_unchanged`)
- **INTEG-FACADE-14.** A transport error or a timeout reaching reservations answers 503
  `Reservations service unavailable`, fail closed. The timeout is
  `RESERVATIONS_TIMEOUT_SECONDS` (10 seconds by default) for each phase of the forward:
  connect, write, each read, and the wait for a connection in the service's pooled
  client (issue #1346); a wait for a pooled connection past it is a timeout too. \
  Enforced in: `services/integration/app/routers/reservations.py` (`_forward`, `reservations_timeout_seconds`); `services/integration/app/config.py` (`reservations_timeout_seconds`); `services/common/herd_common/internal_client.py` (`call_service`, `internal_client_lifespan`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_upstream_unreachable_is_503`, `test_every_forward_takes_its_timeout_from_reservations_timeout_seconds`)
- **INTEG-FACADE-15.** The `{reservation_id}` path segment must be a UUID: anything else
  is FastAPI's 422 (`uuid_parsing` at `["path", "reservation_id"]`) and no upstream call
  is made, so a percent-encoded `?` or a dot segment can never change the upstream route.
  A valid id is forwarded in its canonical lower-case hyphenated form (#1105). \
  Enforced in: `services/integration/app/routers/reservations.py` (`get_reservation`, `cancel_reservation`, `release_reservation`, `get_reservation_wiring_status`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_reservation_id_must_be_a_uuid`, `test_reservation_id_is_forwarded_in_canonical_form`)
- **INTEG-FACADE-16.** Every 2xx body the facade reads from reservations (create, list,
  get, release, wiring status) is read through `read_json_body` and its shape checked
  before use, and one the facade cannot use answers INTEG-FACADE-14's 503
  `Reservations service unavailable`, never a 500 and never upstream text. Unusable
  means: not JSON, not UTF-8, `NaN` or `Infinity`, a lone surrogate, nested past the
  decoder's limit, or a top-level value that is not an object; a wiring status nested
  deeper than `JSON_OBJECT_MAX_DEPTH` (63) levels, the object itself being level 1,
  since it is answered whole and FastAPI's encoder recurses (execution's answer nests
  three; the wiring status checks nothing else, INTEG-FACADE-10); a reservation that is
  not an object, lacks one of `id`, `status`, `device_ids`, `start_time`, `end_time`,
  and `created_at`, holds a time that is not an ISO 8601 time with an offset (as
  reservations renders its timezone-aware times; the v1 model would read a number or a
  string of digits as a Unix time, and a date alone or a time without an offset as a
  naive one), or holds a value the v1 model refuses (an id, a device id, or a
  `topology_id` that is not a UUID string, a `status` or `purpose_category` that is not
  a string, `device_ids` that is not an array); a list answer without an `items` array,
  or with an unusable `total`, `skip`, or `limit` (INTEG-FACADE-7). The answer is
  logged at WARNING with action `v1_reservations_body_unusable` and the helper's reason
  code alone (`not_json`, `too_deep`, `wrong_type`, `wrong_field`). A create answered
  this 503, or INTEG-FACADE-14's after a timeout, may still have been booked: the
  facade cannot tell, and the client is told to list its reservations before it
  retries. Before issue #2023 each such body answered 500, and an absent `items`
  answered an empty list. \
  Enforced in: `services/integration/app/routers/reservations.py` (`_unusable`, `_to_v1`, `_usable_reservation`, `_is_offset_time`, `_REQUIRED_FIELDS`, `_TIME_FIELDS`, `_v1_list`, `create_reservation`, `list_reservations`, `get_reservation`, `release_reservation`, `get_reservation_wiring_status`, `UNAVAILABLE_DETAIL`); `services/common/herd_common/upstream_body.py` (`read_json_body`, `is_page_total`); `services/common/herd_common/json_depth.py` (`nested_deeper_than`, `JSON_OBJECT_MAX_DEPTH`) \
  Pinned by: `services/integration/tests/test_facade.py` (`test_every_route_answers_a_2xx_body_it_cannot_read_with_the_503`, `test_a_wiring_status_nested_past_the_bound_answers_the_503`, `test_a_wiring_status_at_the_bound_is_relayed_verbatim`, `test_to_v1_keeps_every_time_form_reservations_renders`, `test_a_reservation_with_an_honest_time_form_is_answered`, `test_a_reservation_the_facade_cannot_use_answers_the_503`, `test_a_list_answer_without_an_items_array_answers_the_503`, `test_a_list_count_that_is_not_a_json_integer_at_or_above_zero_answers_the_503`, `test_to_v1_refuses_every_field_it_cannot_use_with_wrong_field`, `test_to_v1_keeps_a_view_whose_optional_fields_are_null_or_absent`)

**Out of scope.** Token minting and exchange (`identity-and-access.md`); every rule about
which reservation a caller may act on (`reservations.md`).

### 8.2 Contract version and published contract

**What it does.** External clients read a fixed contract version and a published OpenAPI
document; the running product version is available separately without entering that
contract.

**Surfaces.** `services/integration/app/main.py`; `docs/api/v1-openapi.json`;
`tests/contract/snapshots/v1.json`.

**Rules.**

- **INTEG-VERSION-1.** The facade's OpenAPI `info.version` is the fixed contract version
  `1.0.0`, never the product version. \
  Enforced in: `services/integration/app/main.py` (`app`) \
  Pinned by: `services/integration/tests/test_version.py` (`test_facade_contract_version_untouched`)
- **INTEG-VERSION-2.** `GET /version` answers 200 with `service`, `version`, `build`, and
  `build_date` (`build` is `dev` when unset), and the route is left out of the OpenAPI
  document. By decision (issue #846). \
  Enforced in: `services/integration/app/main.py` (`add_version_route`) \
  Pinned by: `services/integration/tests/test_version.py` (`test_version_answers_200`, `test_version_build_unset_is_dev`, `test_version_absent_from_openapi_paths`)
- **INTEG-VERSION-3.** The contract test compares the running service's method and path
  pairs and its schema signatures (type, required fields, property types) with the
  snapshot, so a removed route or field fails it; query parameters are not recorded, so
  a parameter change does not. `GET /health` is part of the contract. \
  Enforced in: `tests/contract/test_openapi_schema.py` (`_signature`, `_schema_signature`) \
  Pinned by: `tests/contract/test_openapi_schema.py` (`test_openapi_signature_matches_snapshot`)
- **INTEG-VERSION-4.** The published contract is a checked-in file, and a unit test
  compares it with the service's generated document. The two must be equal except for
  three pieces of prose: each operation's `description` (the published ones are
  shorter), `info.title`, and `info.description`. Everything else is compared: the
  `openapi` release, `info.version`, every operation (operation id, summary, tags,
  parameters, request body, each response with its status, description, and schema, and
  security), and every component, field descriptions and FastAPI's validation error
  schemas included. The document served at `/api/v1/openapi.json` adds one `servers`
  entry to the generated one (OPS-DOCS-1), which the published file does not hold. The
  file is in the form a refresh writes (two-space indent, sorted keys, a final newline).
  A refresh, `cd services/integration && HERD_UPDATE_OPENAPI_SNAPSHOTS=1 uv run pytest
  tests/test_published_contract.py`, rewrites the file from the generated document,
  keeping the published operation descriptions, `info.title`, and `info.description` (an
  operation the file does not hold yet takes its generated description), and then runs
  the comparison; any run of the integration unit suite with that variable set refreshes
  it the same way. Each failed comparison names the command. \
  Enforced in: `docs/api/v1-openapi.json` (`HERD External API`); `services/integration/tests/test_published_contract.py` (`refreshed`, `serialized`) \
  Pinned by: `services/integration/tests/test_published_contract.py` (`test_the_published_document_differs_from_the_generated_one_only_in_its_prose`, `test_the_published_document_names_the_served_openapi_release_and_contract_version`, `test_both_documents_hold_the_same_operations`, `test_every_operation_is_published_exactly_as_the_service_serves_it`, `test_every_component_schema_is_published`, `test_the_published_file_is_in_the_form_a_refresh_writes`, `test_a_refresh_keeps_the_published_prose_and_takes_everything_else_from_the_service`, `test_each_operation_promises_its_success_status_and_shape`)

**Out of scope.** The deprecation policy for a future `/api/v2` is prose in
[EXTERNAL_API.md](../EXTERNAL_API.md) (Versioning and deprecation policy); no code
enforces it.

### 8.3 Webhook subscriptions

**What it does.** An admin registers an HTTP endpoint and the event names it wants, gets
back a signing secret once, and can list, read, pause, resume, and delete subscriptions
and read each one's delivery history.

**Surfaces.** The six `/api/v1/webhooks` routes (section 5),
`services/integration/app/routers/webhooks.py`; validation in
`services/integration/app/schemas/webhook.py`. The admin page over them is section 8.14.

**Rules.**

- **INTEG-HOOK-1.** Every subscription route requires a `role` claim of `admin` or
  `superadmin` (IAM-CLAIM-2 in `identity-and-access.md`); any other role is 403. \
  Enforced in: `services/integration/app/routers/webhooks.py` (`require_admin`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_create_requires_admin`); `tests/integration/test_webhooks_flow.py` (`test_webhooks_require_admin`)
- **INTEG-HOOK-2.** `target_url` is 1 to 2048 characters and must start with `http://`
  or `https://`, else 422 (validation envelope). Its host must then resolve to public
  addresses only: every A and AAAA answer must pass `is_public_address` (loopback,
  link-local, RFC 1918, shared address space 100.64.0.0/10, IPv6 unique-local,
  multicast, unspecified, reserved, and IPv4-mapped, 6to4, and Teredo forms are
  refused), an IP literal host is judged as written, and a host that does not resolve
  or answers nothing is refused (fail closed). `WEBHOOK_ALLOWED_HOSTS` admits named
  internal destinations: a hostname entry matching the URL host exactly
  (case-insensitive, trailing dot ignored) is admitted without resolving, and an address
  inside a CIDR entry counts as allowed. A refusal is 422 `target_url must resolve to a
  public address` and nothing is stored. The check and the later connection resolve DNS
  separately (the limit AI-DOCS-11 shares). \
  Enforced in: `services/integration/app/schemas/webhook.py` (`WebhookCreate`, `_validate_url`); `services/integration/app/routers/webhooks.py` (`create_webhook`); `services/integration/app/services/destination.py` (`destination_allowed`, `destination_allowed_sync`, `parse_allowed_hosts`, `TARGET_NOT_PUBLIC_DETAIL`); `services/common/herd_common/public_address.py` (`is_public_address`, `default_resolver`); `services/integration/app/config.py` (`_validate_allowed_hosts`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_create_rejects_non_http_url`); `services/integration/tests/test_webhook_destinations.py` (`test_webhook_target_must_be_public`, `test_webhook_target_public_address_is_accepted`, `test_webhook_target_refused_when_any_answer_is_not_public`, `test_webhook_target_refused_when_host_does_not_resolve`, `test_webhook_target_ip_literal_is_judged_without_resolving`, `test_allowed_hosts_admits_a_named_host_without_resolving`, `test_allowed_hosts_name_match_is_exact`, `test_allowed_hosts_admits_addresses_inside_a_cidr`, `test_allowed_hosts_cidr_does_not_admit_other_private_addresses`, `test_malformed_cidr_refuses_to_boot`, `test_a_cidr_entry_with_host_bits_set_admits_its_whole_network`, `test_the_loaded_allowlist_setting_is_the_one_registration_applies`); `services/common/tests/test_public_address.py` (`test_refused_address_classes`); `tests/integration/test_webhooks_flow.py` (`test_webhook_target_must_be_public`); `services/integration/tests/test_webhook_registration_rules.py` (`test_a_registration_past_a_bound_is_the_exact_item_and_stores_nothing`)
- **INTEG-HOOK-3.** `event_types` is a non-empty list whose every entry is one of the
  seven names in `KNOWN_EVENT_TYPES` (the six reservation names `created`, `updated`,
  `cancelled`, `completed`, `failed`, `expiring_soon` under `reservation.`, and
  `device.health_transition`); an unknown name is 422 naming it and the allowed set. \
  Enforced in: `services/integration/app/schemas/webhook.py` (`KNOWN_EVENT_TYPES`, `_validate_events`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_create_rejects_unknown_event_type`, `test_known_event_types_are_the_documented_seven`); `tests/integration/test_webhooks_flow.py` (`test_unknown_event_type_rejected`, `test_device_health_transition_event_type_accepted`)
- **INTEG-HOOK-4.** Repeated names in `event_types` are stored once, in first-seen order. \
  Enforced in: `services/integration/app/schemas/webhook.py` (`_validate_events`) \
  Pinned by: none
- **INTEG-HOOK-5.** `secret` is optional and at most 512 characters; when omitted a
  random one is generated (`secrets.token_urlsafe(32)`). The 201 answer is the only
  answer of this service that carries the secret (the secrets service's reveal routes
  return it too, INTEG-HOOK-24), and `created_by` is the caller's `sub` when it is a
  UUID, else null. \
  Enforced in: `services/integration/app/routers/webhooks.py` (`create_webhook`, `_principal_id`); `services/integration/app/schemas/webhook.py` (`WebhookCreated`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_create_generates_secret_when_omitted`, `test_create_accepts_explicit_secret`); `services/integration/tests/test_webhooks_router_direct.py` (`test_create_webhook_direct_sets_created_by_from_sub`, `test_principal_id_none_on_malformed_sub`); `services/integration/tests/test_webhook_registration_rules.py` (`test_a_registration_past_a_bound_is_the_exact_item_and_stores_nothing`, `test_a_512_character_secret_is_the_key_stored_and_answered`, `test_a_generated_key_is_32_random_bytes_new_for_every_registration_and_stored`)
- **INTEG-HOOK-6.** The list (newest first) and the single read never carry the secret;
  an unknown id is 404 `Webhook not found`. Every subscription answer (the list, the
  single read, the PATCH answer, and the registration's 201) carries `delete_pending`,
  true exactly when `delete_started_at` is set (INTEG-HOOK-25). The PATCH answer is the
  row as stored after the PATCH committed, so a delete mark another request committed
  between the PATCH's read and its commit shows as `delete_pending` true. \
  Enforced in: `services/integration/app/routers/webhooks.py` (`list_webhooks`, `get_webhook`); `services/integration/app/schemas/webhook.py` (`WebhookResponse`); `services/integration/app/models/webhook.py` (`delete_pending`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_list_omits_secret_and_get_404`); `services/integration/tests/test_webhooks_router_direct.py` (`test_list_webhooks_direct_orders_newest_first`, `test_a_pause_answers_the_row_as_stored_after_its_commit`); `services/integration/tests/test_webhook_signing_keys.py` (`test_an_unfinished_delete_leaves_the_row_marked_and_unsent_and_a_second_one_finishes`, `test_a_marked_row_can_be_paused_and_its_resume_is_refused_and_logged`); `tests/integration/test_webhooks_flow.py` (`test_the_webhooks_page_calls_answer_no_signing_key`, `test_a_delete_that_did_not_finish_receives_nothing_and_a_second_delete_finishes`)
- **INTEG-HOOK-7.** A delete answers 204 with no body and no `content-type` header; an
  unknown id is 404 `Webhook not found`. \
  Enforced in: `services/integration/app/routers/webhooks.py` (`delete_webhook`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_delete_returns_204`); `services/integration/tests/test_webhooks_router_direct.py` (`test_delete_webhook_direct_404_raises_http_exception`)
- **INTEG-HOOK-8.** Every delivery ledger row holds its subscription, its event id, its
  event name, its status, its attempt count, and its creation time: the table refuses a
  row that sets any of them to null (a row that leaves the creation time out gets the
  time of the insert). Deleting a subscription deletes its delivery ledger rows through
  the `ON DELETE CASCADE` foreign key. \
  Enforced in: `services/integration/migrations/versions/0002_webhooks.py` (`CASCADE`); `services/integration/app/models/webhook.py` (`WebhookDelivery`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_subscription_delete_cascades_to_ledger_rows_when_fks_are_enforced`); `tests/integration/test_webhooks_flow.py` (`test_deleting_a_subscription_deletes_its_ledger_rows`); `services/integration/tests/test_delivery_rules.py` (`test_the_ledger_refuses_a_row_missing_a_required_column`)
- **INTEG-HOOK-9.** A subscription is created with `is_active` true. `PATCH
  /webhooks/{webhook_id}` with the body `{"is_active": <boolean>}` pauses (false) or
  resumes (true) it and answers the subscription without its secret (#1078). Any other
  key, a missing or null `is_active`, or a value that is not a JSON boolean is 422 (the
  validation envelope) and changes nothing; an unknown id is 404 `Webhook not found`. The
  delivery ledger is kept. A paused subscription is left out of every event whose
  targets are loaded after the commit (INTEG-HOOK-11) and gains no ledger row for it;
  nothing is queued, so resuming does not replay the events it missed, and a later
  redelivery of an event that has no row for the subscription delivers it normally. A
  delivery whose targets were loaded before the pause is not interrupted: it makes its
  remaining attempts and records its row. The change is logged with action
  `webhook_active_changed`. A resume of a subscription with no signing key is refused
  with 409 (INTEG-HOOK-26). A resume of a subscription whose delete began and has not
  finished (`delete_started_at` set, INTEG-HOOK-25) is refused with 409 `A delete of this
  subscription has not finished, so its signing key may be gone; delete it again`, logged
  with action `webhook_resume_refused`, before anything changes; pausing it is allowed and
  changes no delivery. \
  Enforced in: `services/integration/app/routers/webhooks.py` (`update_webhook`, `DELETE_PENDING_DETAIL`); `services/integration/app/schemas/webhook.py` (`WebhookUpdate`); `services/integration/app/services/delivery.py` (`load_matching_targets`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_patch_pauses_and_resumes_a_subscription`, `test_patch_requires_admin`, `test_patch_unknown_webhook_is_404`, `test_patch_refuses_anything_but_a_boolean_is_active`, `test_patch_keeps_the_delivery_ledger`, `test_paused_subscription_gets_no_new_event_and_nothing_queued`, `test_delivery_loaded_before_a_pause_finishes_its_attempts`); `services/integration/tests/test_webhooks_router_direct.py` (`test_create_webhook_direct_sets_created_by_from_sub`, `test_update_webhook_direct_toggles_is_active`, `test_update_webhook_direct_404_raises_http_exception`); `services/integration/tests/test_webhook_signing_keys.py` (`test_an_unfinished_delete_leaves_the_row_marked_and_unsent_and_a_second_one_finishes`, `test_a_marked_row_can_be_paused_and_its_resume_is_refused_and_logged`); `tests/integration/test_webhooks_flow.py` (`test_paused_webhook_receives_nothing_until_resumed`, `test_a_delete_that_did_not_finish_receives_nothing_and_a_second_delete_finishes`)
- **INTEG-HOOK-10.** The delivery history of a subscription is returned newest first;
  `limit` defaults to 100 and is clamped into 1 to 500 rather than refused; an unknown
  subscription is 404 `Webhook not found`. \
  Enforced in: `services/integration/app/routers/webhooks.py` (`list_deliveries`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_deliveries_endpoint_lists_ledger`, `test_deliveries_endpoint_404_for_missing_webhook`, `test_deliveries_endpoint_clamps_limit`); `services/integration/tests/test_webhooks_router_direct.py` (`test_list_deliveries_direct_orders_newest_first_and_returns_rows`); `services/integration/tests/test_webhook_registration_rules.py` (`test_the_delivery_history_answers_100_by_default_and_at_most_500`)

- **INTEG-HOOK-24.** A registration stores the signing key (the given `secret`, or the
  generated one) in the secrets service before the subscription row is written: one
  `POST /internal/secrets` with `INTERNAL_API_TOKEN` (OPS-SECRET-22), the secret named
  `webhook-signing-key-<subscription id>`, of type `token`, with the data
  `{"hmac_key": <key>}` and `managed_by` `integration`; the admin's token never reaches
  the secrets service (issue #1650). The row keeps only the new secret's id in
  `signing_key_id`; no column of any integration table holds the key, and no answer of
  the integration service other than the 201 carries it (INTEG-HOOK-5). The secrets
  service does only to a caller with the internal token (OPS-SECRET-9): its admin
  reveal, replace, and delete refuse the managed secret (OPS-SECRET-21), and inventory
  refuses it as a hypervisor credential (INV-HYP-17 in `inventory.md`); see Limits by
  decision. When the secrets service cannot store it (unreachable, timed out, no
  internal token configured, or any answer but a 201 whose body carries a UUID `id`),
  the answer is 503
  `Secrets service unavailable`, nothing is stored, and the log action is
  `webhook_signing_key_store_failed`. When the commit of the row raises after the key
  was stored, or the request is cancelled while the commit runs, a cleanup runs to its
  end, shielded from cancellation, before the error or the cancellation propagates: it
  rolls the session back and reads the row again by id. When the cleanup itself raises,
  the cleanup's error propagates instead, with the commit's error as its context. When no row is found the key is
  deleted through the internal delete of INTEG-HOOK-25, and a delete that fails is logged with action
  `webhook_signing_key_orphaned`. When the row is found (the commit
  reached the database before the error) the key is kept and the log action is
  `webhook_signing_key_kept`. When the read fails the key is kept and the log action is
  `webhook_signing_key_orphaned`, with the subscription id to check. Each
  `webhook_signing_key_orphaned` line names the key's secret id and name and the one way
  to remove it, `DELETE /internal/secrets/<id>?managed_by=integration` with the internal
  token (OPS-SECRET-23): the key is a managed secret, so the admin delete refuses it
  (OPS-SECRET-21). The line ends by pointing at `docs/TROUBLESHOOTING.md`, whose section
  for the log action has the command, which runs on the HERD host inside the secrets
  container. \
  Enforced in: `services/integration/app/routers/webhooks.py` (`create_webhook`, `_run_to_completion`, `_settle_unwritten_registration`, `_remove_orphaned_key`); `services/integration/app/services/signing_keys.py` (`store_signing_key`, `delete_signing_key`, `signing_key_name`, `SIGNING_KEY_FIELD`, `MANAGED_BY`) \
  Pinned by: `services/integration/tests/test_webhook_signing_keys.py` (`test_registration_stores_the_key_in_secrets_and_only_its_id_in_the_row`, `test_no_table_of_the_integration_schema_holds_the_key`, `test_registration_is_503_and_stores_nothing_when_the_key_cannot_be_stored`, `test_a_row_that_cannot_be_written_removes_the_stored_key`, `test_a_key_that_cannot_be_removed_after_a_failed_insert_is_logged_by_name`, `test_a_failed_insert_whose_outcome_cannot_be_read_keeps_the_key`, `test_a_commit_that_wrote_the_row_and_then_raised_keeps_the_key`, `test_a_request_cancelled_at_the_commit_still_removes_the_stored_key`, `test_a_cancellation_during_the_cleanup_of_a_failed_insert_finishes_it_and_propagates`, `test_store_posts_the_key_over_the_internal_route_as_a_managed_secret`, `test_store_without_an_internal_token_stores_nothing_and_sends_nothing`, `test_store_refuses_every_answer_but_a_201_with_an_id`); `tests/integration/test_webhooks_flow.py` (`test_a_webhook_signing_key_is_managed_by_the_integration_service`); `services/integration/tests/test_webhook_registration_rules.py` (`test_a_row_not_written_removes_its_key_whatever_other_rows_exist`, `test_a_row_not_written_through_the_route_removes_its_key_and_answers_500`, `test_a_cleanup_that_itself_fails_is_raised_not_swallowed`)
- **INTEG-HOOK-25.** A delete of a subscription with a `signing_key_id` makes three
  writes, in order (issue #1771). First it sets `delete_started_at` and commits, unless an
  earlier attempt set it (the first attempt's time is kept); from then on the
  subscription is left out of every event whose targets are loaded after the mark
  commits (INTEG-HOOK-11) and its resume is refused (INTEG-HOOK-9), and nothing clears
  the mark. A fan-out that loaded its targets before the mark committed is not
  interrupted: its delivery to the subscription finishes, and records `signing key not
  found` (INTEG-HOOK-27) when the key is gone by the time it reads it, or delivers as
  usual when its read finds the key. Second it removes the signing key from the
  secrets service: one `DELETE /internal/secrets/{signing_key_id}?managed_by=integration`
  with `INTERNAL_API_TOKEN` (OPS-SECRET-23; the admin's token never reaches the secrets
  service), where a 204, or a 404 whose body is the secrets service's own `{"detail":
  "Secret not found"}` (the key is already gone), counts as removed; any other 404 (a bare
  one, the framework's `Not Found` that a secrets service without the internal delete
  answers, or a body that is not that JSON object) is the 503 below. Third it deletes the
  row, its ledger with it (INTEG-HOOK-8), and answers 204. A 409 whose detail's `error` is
  `secret_in_use` (a hypervisor references the secret, OPS-SECRET-13; since issue #1650
  only a hypervisor pointed at the key before the key was marked managed, by an
  inventory still running an older release during that upgrade, while an older release
  ran after a downgrade (the secrets downgrade drops the mark and the next upgrade sets
  it again), or by a row changed by hand, INV-HYP-17) answers 409
  `The signing key of this subscription is the credential of at least one hypervisor in
  inventory; point each such hypervisor at another secret or delete it, then delete the
  subscription again` (issue #1788: a hypervisor is the only holder the reference check
  reports, so the answer says a hypervisor holds the key, naming none, in the same words
  for one hypervisor or several), the
  log action is `webhook_signing_key_in_use`, and the secrets service's detail, with its
  hypervisor ids and names, reaches neither the answer nor any log record. When the
  key cannot be removed for any other reason (unreachable, timed out, no internal token
  configured, or any other answer, a 401, a 403, every 5xx, the secrets service's
  OPS-SECRET-14 refusal, every other 404, and any other 409, such as `This secret is not
  managed by the calling service` or a `detail` that is the bare string `secret_in_use`,
  included), the answer is 503 `Secrets service unavailable` and the log action is
  `webhook_signing_key_delete_failed`. What a delete can leave behind: after a 409 or a
  503, or when the request stops after the first write (a commit that fails, a
  cancellation, a process that stops), the row is kept with the mark, `delete_pending`
  true in every answer that lists it (INTEG-HOOK-6), and its key may or may not still
  exist: a timeout, a dropped connection, or a 5xx does not say whether the secrets
  service removed it. When the first write itself fails, nothing is sent and the row is
  unchanged. So the row is never deleted while its key may still exist, and no event
  whose targets are loaded after the mark commits is delivered to the subscription.
  Deleting it again repairs it: the key's removal is safe to repeat, since a key already
  removed answers `Secret not found`, which counts as removed. The mark is forward-only
  because a refusal that cleared it could make a row live again while an earlier
  attempt, whose answer was lost, had removed its key. A row with no `signing_key_id`
  (INTEG-HOOK-26) is deleted without a call and without the mark. Migration 0005 adds
  `delete_started_at`, null on every existing row; its downgrade pauses every row whose
  delete had begun, then drops the column, so the older release does not deliver to a
  row whose key may be gone. The mark does not survive a downgrade followed by an
  upgrade: such a row comes back paused with `delete_started_at` null, so a resume of it
  is allowed although its key may be gone; delete it instead. \
  Enforced in: `services/integration/app/routers/webhooks.py` (`delete_webhook`, `SIGNING_KEY_IN_USE_DETAIL`); `services/integration/app/models/webhook.py` (`delete_started_at`, `delete_pending`); `services/integration/migrations/versions/0005_webhook_delete_started_at.py` (`upgrade`, `downgrade`); `services/integration/app/services/signing_keys.py` (`delete_signing_key`, `_is_in_use_refusal`, `_is_secret_not_found`, `SECRET_NOT_FOUND_DETAIL`, `SigningKeyInUse`, `MANAGED_BY`) \
  Pinned by: `services/integration/tests/test_webhook_signing_keys.py` (`test_delete_removes_the_key_then_the_row`, `test_delete_of_a_key_already_gone_still_deletes_the_row`, `test_delete_is_503_and_deletes_nothing_when_the_key_cannot_be_removed`, `test_delete_of_a_key_in_use_is_409_and_deletes_nothing`, `test_the_in_use_refusal_says_a_hypervisor_holds_the_key_for_every_count`, `test_no_secrets_service_text_reaches_the_503_or_any_log_record`, `test_delete_of_a_row_without_a_key_id_calls_no_secrets_route`, `test_delete_direct_503_raises_with_the_fixed_detail`, `test_delete_sends_the_internal_token_as_the_manager_and_accepts_204_and_404`, `test_delete_without_an_internal_token_removes_nothing_and_sends_nothing`, `test_delete_refuses_every_other_answer`, `test_delete_of_a_key_not_managed_here_is_503_and_deletes_nothing`, `test_the_not_found_detail_is_the_one_the_secrets_internal_delete_answers`, `test_an_unfinished_delete_leaves_the_row_marked_and_unsent_and_a_second_one_finishes`, `test_a_fan_out_loaded_before_the_mark_finishes_its_delivery_to_the_marked_row`, `test_a_marked_row_can_be_paused_and_its_resume_is_refused_and_logged`, `test_a_refusal_after_an_unconfirmed_removal_never_makes_the_row_live_again`, `test_a_mark_that_cannot_be_committed_sends_nothing_and_leaves_the_row_live`, `test_a_row_that_cannot_be_deleted_after_its_key_went_stays_marked_until_deleted_again`, `test_a_delete_cancelled_after_the_key_went_stays_marked_until_deleted_again`, `test_a_live_row_whose_key_is_already_gone_is_recorded_failed_and_deleted_on_request`); `services/integration/tests/test_delete_started_at_migration.py` (`test_upgrade_adds_delete_started_at_null_on_every_row_and_changes_no_row`, `test_downgrade_pauses_exactly_the_rows_whose_delete_began_and_drops_the_column`); `tests/integration/test_webhooks_flow.py` (`test_a_webhook_signing_key_is_managed_by_the_integration_service`, `test_a_delete_that_did_not_finish_receives_nothing_and_a_second_delete_finishes`)
- **INTEG-HOOK-26.** Migration 0003 removes the keys stored in the integration schema
  before issue #1106: it overwrites every stored key with an empty string, sets every
  existing subscription's `is_active` to false, adds the nullable `signing_key_id`, and
  drops the `secret` column. Those keys are not carried into the secrets service, so a
  subscription registered before the upgrade stays paused with no `signing_key_id`. A
  `PATCH` that resumes a subscription with no `signing_key_id` is refused with 409 `This
  subscription has no signing key; delete it and register it again`, logged with action
  `webhook_resume_refused`, before anything changes; pausing it is allowed. An admin
  deletes it and registers the endpoint again, which issues a new key. The downgrade
  restores the column with a fresh random value per row and keeps every row paused. \
  Enforced in: `services/integration/migrations/versions/0003_webhook_signing_key_in_secrets.py` (`upgrade`, `downgrade`); `services/integration/app/routers/webhooks.py` (`update_webhook`, `NO_SIGNING_KEY_DETAIL`) \
  Pinned by: `services/integration/tests/test_signing_key_migration.py` (`test_upgrade_drops_the_key_column_pauses_every_row_and_adds_the_key_id`, `test_upgrade_empties_every_stored_key_before_it_drops_the_column`, `test_downgrade_restores_a_fresh_random_key_per_row_and_keeps_rows_paused`); `services/integration/tests/test_webhook_signing_keys.py` (`test_resuming_a_subscription_without_a_key_is_409_and_changes_nothing`, `test_resuming_a_subscription_with_a_key_is_allowed`, `test_resume_direct_without_a_key_raises_before_any_change`)

**Out of scope.** Changing a subscription's URL, event names, or description (the only
update is `is_active`); rotating a signing key other than by deleting and re-registering
(the stored secret is managed by this service, so the secrets service's admin routes
refuse to replace or delete it, OPS-SECRET-21).

### 8.4 Webhook delivery

**What it does.** When a subscribed event happens, every matching endpoint receives the
event as JSON with a signature it can verify; a failing endpoint is retried a few times
and then recorded as dead without holding up anyone else.

**Surfaces.** `handle_event` in `services/integration/app/services/nats_consumer.py`;
`load_matching_targets` and `deliver_one` in
`services/integration/app/services/delivery.py`; the ledger route
`GET /api/v1/webhooks/{webhook_id}/deliveries`.

**Rules.**

- **INTEG-HOOK-11.** An event is delivered to every subscription that, when the event's
  targets are loaded, is active, lists the payload's `event` value, and has no delete
  under way (`delete_started_at` null, INTEG-HOOK-25); a subscription for other names, or
  one whose delete began before the targets are loaded, receives nothing and gains no
  ledger row. A fan-out that loaded a subscription before its mark committed is not
  interrupted: its delivery finishes, and records `signing key not found`
  (INTEG-HOOK-27) when the key is gone by the time it reads it. \
  Enforced in: `services/integration/app/services/delivery.py` (`load_matching_targets`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_load_matching_targets_filters_by_event_and_active`, `test_load_matching_targets_leaves_out_a_subscription_whose_delete_began`); `services/integration/tests/test_webhook_signing_keys.py` (`test_an_unfinished_delete_leaves_the_row_marked_and_unsent_and_a_second_one_finishes`, `test_a_fan_out_loaded_before_the_mark_finishes_its_delivery_to_the_marked_row`, `test_a_refusal_after_an_unconfirmed_removal_never_makes_the_row_live_again`); `tests/integration/test_webhooks_flow.py` (`test_a_delete_that_did_not_finish_receives_nothing_and_a_second_delete_finishes`); `services/integration/tests/test_nats_consumer.py` (`test_handle_event_routes_health_transition_to_matching_subscription`, `test_handle_event_health_transition_not_delivered_to_reservation_only_subscription`); `tests/integration/test_webhooks_flow.py` (`test_webhook_delivered_for_health_transition`)
- **INTEG-HOOK-12.** The POST body is the consumed message's exact bytes, with
  `Content-Type: application/json` and `X-HERD-Signature: sha256=<hex>`, the lowercase
  hex HMAC-SHA256 of those bytes keyed by the subscription's signing key, read from the
  secrets service for that delivery (INTEG-HOOK-27). \
  Enforced in: `services/integration/app/services/delivery.py` (`deliver_one`); `services/common/herd_common/webhooks.py` (`sign_body`, `WEBHOOK_SIGNATURE_HEADER`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_delivery_2xx_writes_delivered_row`, `test_sign_body_is_stable_and_verifiable`)
- **INTEG-HOOK-13.** Each attempt is bounded by `WEBHOOK_DELIVERY_TIMEOUT_SECONDS`; a
  timeout, transport error, or non-2xx answer is retried up to
  `WEBHOOK_DELIVERY_ATTEMPTS` attempts in all (4 by default), 0.5 seconds apart at first and doubling to
  a 5 second cap. Redirects are not followed: a 3xx answer is a failed attempt. A 2xx
  writes a `delivered` row with the attempt count, the status code, and `delivered_at`. \
  Enforced in: `services/integration/app/services/delivery.py` (`deliver_one`, `RETRY_INITIAL_DELAY`, `RETRY_MAX_DELAY`); `services/integration/app/config.py` (`webhook_delivery_attempts`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_delivery_2xx_writes_delivered_row`, `test_delivery_persistent_failure_retries_then_dead`, `test_delivery_connection_error_is_retried_then_dead`); `services/integration/tests/test_webhook_destinations.py` (`test_delivery_does_not_follow_redirects`); `tests/integration/test_webhooks_flow.py` (`test_webhook_delivered_exactly_once`); `services/integration/tests/test_delivery_rules.py` (`test_the_waits_between_attempts_double_from_half_a_second_to_a_5_second_cap`, `test_with_nothing_configured_an_event_is_attempted_4_times`, `test_each_attempt_is_cut_at_the_delivery_timeout`)
- **INTEG-HOOK-14.** When every attempt fails the row is written `dead`, with the attempt
  count, the status of the last answer received (null when none came), and `last_error`,
  which is only `upstream answered HTTP <status>` when the last attempt got an answer or
  `delivery failed (<ClassName>)` otherwise; the exception's own text (which can carry the
  URL and transport detail) goes to the log message (`webhook_delivery_dead`), never to
  the row or the deliveries read. \
  Enforced in: `services/integration/app/services/delivery.py` (`deliver_one`, `delivery_error_text`, `_record`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_delivery_persistent_failure_retries_then_dead`, `test_delivery_connection_error_is_retried_then_dead`); `services/integration/tests/test_webhook_destinations.py` (`test_delivery_ledger_records_the_answer_status_only`, `test_delivery_ledger_records_the_exception_class_only`); `tests/integration/test_webhooks_flow.py` (`test_webhook_failure_dead_letters`); `services/integration/tests/test_delivery_rules.py` (`test_the_ledger_refuses_a_row_missing_a_required_column`)
- **INTEG-HOOK-15.** A redelivered or republished event whose row is `dead` is POSTed
  again, and the same row is overwritten with the new outcome and a fresh attempt
  count; `response_status` and `last_error` are those of the new pass. \
  Enforced in: `services/integration/app/services/delivery.py` (`deliver_one`, `_record`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_redelivered_event_with_dead_row_is_retried_and_overwrites_it`, `test_redelivered_event_with_dead_row_that_fails_again_resets_attempts`)
- **INTEG-HOOK-16.** When a concurrent delivery of the same (subscription, event) wrote
  its row first, the losing insert is rolled back and logged, and the delivery returns
  its own outcome without raising; the ledger keeps the first writer's row. \
  Enforced in: `services/integration/app/services/delivery.py` (`_record`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_concurrent_delivery_that_wrote_first_wins_the_ledger_row`)
- **INTEG-HOOK-17.** A redelivered or republished event whose row for a subscription is
  `delivered` is not POSTed again and gains no second row. \
  Enforced in: `services/integration/app/services/delivery.py` (`deliver_one`); `services/integration/app/models/webhook.py` (`uq_webhook_delivery_subscription_event`) \
  Pinned by: `services/integration/tests/test_webhooks.py` (`test_redelivered_event_with_delivered_row_is_skipped`); `tests/integration/test_webhooks_flow.py` (`test_webhook_delivered_exactly_once`); `services/integration/tests/test_delivery_rules.py` (`test_a_delivered_row_of_another_event_or_subscription_never_skips_a_delivery`)
- **INTEG-HOOK-18.** The ledger key is the payload's `event_id`, else the message's
  `<stream>:<sequence>`. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`process_message`); `services/common/herd_common/outbox.py` (`event_dedupe_key`) \
  Pinned by: `services/integration/tests/test_nats_consumer.py` (`test_handle_event_calls_deliver_one_with_expected_args`, `test_process_message_hands_the_handler_the_payload_event_id_as_dedupe_key`); `services/common/tests/test_outbox.py` (`test_dedupe_key_prefers_payload_event_id`, `test_dedupe_key_falls_back_to_stream_sequence`)
- **INTEG-HOOK-19.** A failure to POST never fails the message: it ends in a `dead` row.
  An unexpected error while delivering to one subscription (a ledger write that raises)
  is logged, the other subscriptions are still delivered, and the message is acked, so
  that subscription's event is not retried. By decision; see the comment in
  `handle_event`. The one delivery outcome that fails the message is a signing key that
  could not be read (INTEG-HOOK-27). \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`handle_event`) \
  Pinned by: `services/integration/tests/test_nats_consumer.py` (`test_handle_event_swallows_unexpected_delivery_exception`, `test_handle_event_logs_no_error_when_every_delivery_returns_an_outcome`)
- **INTEG-HOOK-20.** An event without an `event` field, or with no matching subscription,
  is delivered nowhere and acked. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`handle_event`) \
  Pinned by: `services/integration/tests/test_nats_consumer.py` (`test_handle_event_missing_event_field_is_noop`, `test_handle_event_no_targets_is_noop`)
- **INTEG-HOOK-21.** The deliveries for one event run concurrently, each in its own
  database session, with the timeout and attempt count read from settings. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`handle_event`) \
  Pinned by: `services/integration/tests/test_nats_consumer.py` (`test_handle_event_calls_deliver_one_with_expected_args`); `services/integration/tests/test_delivery_rules.py` (`test_with_nothing_configured_an_event_is_attempted_4_times`)
- **INTEG-HOOK-22.** When a message has neither an `event_id` nor JetStream metadata, the
  ledger key is the text `None`, shared by every such message. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`handle_event`) \
  Pinned by: none
- **INTEG-HOOK-23.** Before any POST the destination rule of INTEG-HOOK-2 is checked
  again against the stored `target_url`, so a subscription stored before the rule or a
  host whose answers changed is caught. A destination that is not allowed, or whose host
  does not resolve, gets a `failed` row with `attempts` 0, `response_status` null, and
  `last_error` `destination not allowed`; nothing is sent, no retry runs, the message is
  acked, and the log action is `webhook_destination_refused`. A `failed` row is not
  `delivered`, so a redelivered event checks again. \
  Enforced in: `services/integration/app/services/delivery.py` (`deliver_one`); `services/integration/app/services/destination.py` (`destination_allowed`, `DESTINATION_NOT_ALLOWED`) \
  Pinned by: `services/integration/tests/test_webhook_destinations.py` (`test_delivery_to_a_destination_not_allowed_is_failed_and_not_sent`, `test_delivery_to_an_internal_literal_is_failed`, `test_delivery_to_an_allowed_host_is_sent`, `test_failed_destination_row_is_retried_on_redelivery`)
- **INTEG-HOOK-27.** After the destination check and before any POST, each delivery reads
  the subscription's signing key from the secrets service through
  `GET /internal/secrets/{signing_key_id}/value` with `INTERNAL_API_TOKEN` (10 second
  timeout); nothing caches it. A key that is gone (no `signing_key_id`, a 404 or a 409
  answer, a secret whose `name` is not `webhook-signing-key-<subscription id>`, or data
  whose `hmac_key` is missing, not text, or empty) gets a `failed` row
  with `attempts` 0, `response_status` null, and `last_error` `signing key not found`;
  nothing is sent, the message is acked, and the log action is
  `webhook_signing_key_missing`. A key that cannot be read now (the secrets service
  unreachable or timed out, `INTERNAL_API_TOKEN` unset, or any other answer, a 401 or 403
  for a refused token and every 5xx included, or a 200 body that is not a JSON object)
  gets a `failed` row with `last_error` `signing key unavailable`; nothing is sent and the
  log action is `webhook_signing_key_unavailable`. Once every delivery of that event has
  finished, the handler raises `SigningKeyRetry`, so the message is NAK'd and redelivered
  on the INTEG-CONSUME-8 schedule, and dead-lettered at the fifth delivery: the
  redelivery skips each subscription already `delivered` (INTEG-HOOK-17) and POSTs again
  to each whose row is `dead` or `failed` (INTEG-HOOK-15, INTEG-HOOK-23). With the
  default `NATS_NAK_BACKOFF_SECONDS` of `1,5,15,60,120` the four NAKs ask for delays of
  1, 5, 15, and 60 seconds, so the fifth and last delivery comes no sooner than 81
  seconds after the first (the fifth entry is not used); a key still unreadable then
  leaves the `failed` row, and no HERD service reads the dead-letter subject back. No
  delivery is ever signed with an empty or placeholder key. The read, the store, and the
  delete each use a timeout of `SECRETS_TIMEOUT_SECONDS` (10 seconds by default, issue
  #1346) for every phase (connect, read, write, and the wait for a pooled connection). \
  Enforced in: `services/integration/app/services/delivery.py` (`deliver_one`, `SIGNING_KEY_NOT_FOUND`, `SIGNING_KEY_UNAVAILABLE`, `KEY_UNAVAILABLE`); `services/integration/app/services/signing_keys.py` (`fetch_signing_key`, `SigningKeyMissing`, `SigningKeyUnavailable`, `secrets_timeout_seconds`); `services/integration/app/config.py` (`secrets_timeout_seconds`); `services/integration/app/services/nats_consumer.py` (`handle_event`, `SigningKeyRetry`, `NATS_NAK_BACKOFF_SECONDS`, `NATS_MAX_DELIVER`) \
  Pinned by: `services/integration/tests/test_webhook_signing_keys.py` (`test_delivery_reads_the_key_over_the_internal_route_and_signs_with_it`, `test_a_key_that_is_gone_fails_the_delivery_without_sending`, `test_an_unavailable_key_fails_the_delivery_without_sending_and_asks_for_a_retry`, `test_an_unavailable_key_naks_the_event_and_the_redelivery_sends_only_what_is_owed`, `test_a_key_still_unavailable_at_the_last_delivery_is_dead_lettered`, `test_a_missing_key_does_not_nak_the_event`, `test_a_live_row_whose_key_is_already_gone_is_recorded_failed_and_deleted_on_request`, `test_a_fan_out_loaded_before_the_mark_finishes_its_delivery_to_the_marked_row`, `test_a_refused_destination_reads_no_key`, `test_fetch_reads_the_internal_route_with_the_internal_token_only`, `test_fetch_classifies_every_answer_and_never_yields_a_key`, `test_fetch_without_a_key_id_is_missing_and_sends_nothing`, `test_fetch_without_an_internal_token_is_unavailable_and_sends_nothing`, `test_store_posts_the_key_over_the_internal_route_as_a_managed_secret`, `test_delete_sends_the_internal_token_as_the_manager_and_accepts_204_and_404`, `test_every_secrets_call_takes_its_timeout_from_secrets_timeout_seconds`); `tests/integration/test_webhooks_flow.py` (`test_signing_key_lives_in_the_secrets_service`)
- **INTEG-HOOK-28.** No log line, ledger row, or exception message of the integration
  service, and no answer of it other than the registration's 201, carries a signing key
  (the secrets service's internal reveals do, INTEG-HOOK-24): a failure to store, read, or
  remove one is
  logged and raised with a fixed reason only (an HTTP status, a transport exception's
  class name, or a fixed code), and the exceptions of `signing_keys` carry neither a
  cause nor a context. \
  Enforced in: `services/integration/app/services/signing_keys.py` (`fetch_signing_key`, `store_signing_key`, `delete_signing_key`, `_ReasonError`); `services/integration/app/routers/webhooks.py` (`create_webhook`, `delete_webhook`); `services/integration/app/services/nats_consumer.py` (`SigningKeyRetry`) \
  Pinned by: `services/integration/tests/test_webhook_signing_keys.py` (`test_no_log_record_of_a_full_cycle_holds_the_key`, `test_fetch_classifies_every_answer_and_never_yields_a_key`, `test_store_refuses_every_answer_but_a_201_with_an_id`, `test_the_retry_exception_carries_fixed_text_only`, `test_each_signing_key_failure_reads_as_its_summary_and_fixed_reason`)
- **INTEG-HOOK-29.** A registration whose `target_url` or `description` holds a NUL
  character, anywhere in the string, answers 422 with one item `{"type":
  "text_holds_nul", "loc": ["body", "<field>"], "msg": "Value holds a NUL character,
  which no database column takes"}` before the route runs: no subscription row is
  written and no signing key is stored in the secrets service. PostgreSQL refuses a
  NUL in the subscription's text columns (SQLSTATE 22021); before issue #1764 the
  schema took one, so the route stored the key, failed at the commit, removed the key
  again, and answered 500, which the page reads as "may have been registered". The v1
  reservation create (INTEG-FACADE) refuses a NUL in `purpose` the same way, before
  anything is forwarded to reservations. A tab or a line break is accepted. \
  Enforced in: `services/common/herd_common/column_text.py` (`ColumnText`, `refuse_nul`, `NUL_TEXT_TYPE`, `NUL_TEXT_MESSAGE`); `services/integration/app/schemas/webhook.py` (`WebhookCreate`); `services/integration/app/schemas/reservation.py` (`V1ReservationRequest`) \
  Pinned by: `services/integration/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_a_webhook_with_a_nul_is_a_422_that_stores_no_row_and_no_key`, `test_a_webhook_with_tabs_and_newlines_in_its_description_is_registered`, `test_a_v1_reservation_with_a_nul_purpose_is_a_422_before_any_forward`); `services/integration/tests/test_request_text_nul_live_pg.py` (`test_a_registration_with_a_nul_is_a_422_with_no_query_and_no_key`, `test_postgres_refuses_a_nul_in_a_subscription`)

**Out of scope.** The JetStream transport and its redelivery timing
(`operations-and-observability.md`); a receiver's own deduplication, which
[EXTERNAL_API.md](../EXTERNAL_API.md) asks of it.

### 8.5 Webhook event consumer

**What it does.** Two durable consumers read the reservation and health streams and hand
each message to the delivery fan-out of section 8.4, so a slow receiver neither stalls
the stream nor causes a duplicate.

**Surfaces.** `start_nats_consumer`, `stop_nats_consumer`, `process_message`, and
`SUBSCRIPTIONS` in `services/integration/app/services/nats_consumer.py`, on the shared
durable-consumer runtime (`run_durable_consumer`, `stop_durable_consumer`,
`process_durable_batch`, and `process_durable_message` in
`services/common/herd_common/jetstream.py`, issue #1350); startup in
`services/integration/app/main.py`.

**Rules.**

- **INTEG-CONSUME-1.** Two durable pull consumers run: `integration-webhooks-consumer` on
  `HERD_RESERVATIONS` filtered to `herd.reservations.*`, and
  `integration-webhooks-health-consumer` on `HERD_HEALTH` filtered to `herd.health.*`,
  each with `max_deliver` 5, `ack_wait` `NATS_ACK_WAIT_SECONDS`, and no `backoff`, each
  created or updated on the server before it binds, and both dispatching to the same
  handler. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`start_nats_consumer`, `SUBSCRIPTIONS`, `NATS_DURABLE`, `HEALTH_DURABLE`, `NATS_MAX_DELIVER`, `NATS_ACK_WAIT_SECONDS`); `services/common/herd_common/jetstream.py` (`run_durable_consumer`) \
  Pinned by: `services/integration/tests/test_nats_consumer_lifecycle.py` (`test_start_nats_consumer_wires_both_subscriptions`, `test_the_durables_keep_their_server_side_names_and_settings`); `services/integration/tests/test_nats_consumer.py` (`test_health_consumer_config_pinned`); `services/common/tests/test_durable_consumer_runtime.py` (`test_a_good_start_configures_binds_and_runs_every_durable`); `tests/integration/test_nats_consumer_configs_live.py` (`test_consumers_have_real_ack_wait_and_no_backoff`)
- **INTEG-CONSUME-2.** Each loop fetches one message per pull with a 5 second wait; an
  empty wait fetches again, and any other fetch error is logged, waits 5 seconds, and
  fetches again. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`start_nats_consumer`, `NATS_FETCH_TIMEOUT_SECONDS`); `services/common/herd_common/jetstream.py` (`run_durable_consumer`) \
  Pinned by: `services/integration/tests/test_nats_consumer_lifecycle.py` (`test_consumer_loop_fetches_one_message_at_a_time_on_both_subscriptions`, `test_consumer_loop_continues_after_idle_timeout`, `test_consumer_loop_survives_fetch_exception_and_retries`, `test_start_hands_the_runtime_the_service_settings`); `services/common/tests/test_durable_consumer_runtime.py` (`test_every_fetch_asks_for_one_message`, `test_every_fetch_waits_the_fetch_timeout_it_is_handed`, `test_a_fetch_error_pauses_the_fetch_timeout_before_the_next_fetch`, `test_a_fetch_error_is_logged_and_the_loop_fetches_again`)
- **INTEG-CONSUME-3.** A failed start is logged and the service serves its API while the
  start is retried in the background with no restart (issue #1350, the decision on
  #1593): the shared runtime's retry waits 1 second, then twice as long each time up to
  60 seconds, until the start succeeds or the service stops, and starts over at 1 second
  after an attempt that connected or started a consumer. A failed connect (bounded,
  `operations-and-observability.md` OPS-NATS-1) starts neither consumer and is retried as
  a whole; after a good connect the connection is kept, the reservations durable is set
  up first, then the health one, a setup that raises stops that attempt there, and the
  retry sets up only the durables not running, so a failed health setup leaves the
  reservations consumer running. The durables read every message they have not acked
  that the stream still holds, so an event waits and is processed once its consumer
  starts, while it is still within the stream's max age (issue #1418). A failed connect
  logs `NATS connect failed (<class>); not running: integration-webhooks-consumer,
  integration-webhooks-health-consumer. The start is retried in this process at
  intervals that start at 1s and double up to 60s, until it succeeds or the service
  stops; a later attempt that fails the same way is not logged again, but while the
  start keeps failing a reminder is logged at the first failed attempt 300s or more
  after the first failure or the last reminder; events published to their streams
  meanwhile wait there, kept up to each stream's max age, and are processed once these
  consumers start`. A failed setup logs `NATS consumer setup
  failed for durable <durable> on stream <stream> (<class>[, err_code=<n>]); not running:
  <durables>; still running: <durables or none>. The connection is kept, and the setup
  of each consumer not running is retried in this process at intervals that start at 1s
  and double up to 60s, until it succeeds or the service stops; a later attempt that
  fails the same way is not logged again, but while the start keeps failing a reminder
  is logged at the first failed attempt 300s or more after the first failure or the last
  reminder; events published to their streams meanwhile wait there, kept up to each
  stream's max age, and are processed once these consumers start`. A failure to ensure a
  stream logs `JetStream stream <stream> could not be
  checked or created (<class>[, err_code=<n>]); the consumer setup on it goes ahead, and
  fails if the stream is missing`, and the setup goes on. Each of these lines is logged
  once per attempt class (the step, the durable or stream, and the error label). The
  reminder (OPS-NATS-16) reads `NATS consumers still not running <n> seconds after the
  first failed start: <durables not running>. The latest attempt failed (<class>); the
  start is still retried in this process`. Every line carries the exception class name
  only (the setup and stream-check lines add a JetStream API error's integer
  `err_code`), never its text, a server description, or the NATS URL; a retried
  connect does not log the NATS client's own traceback for each failed try, the first
  connect still does. When the retry starts every consumer it logs `Integration webhook NATS
  consumers started (reservations + health)`, the line a start that succeeds at once
  logs. A cancellation raised by the first attempt's connect or a setup step is not
  logged, propagates, and starts no retry. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`start_nats_consumer`); `services/common/herd_common/jetstream.py` (`run_durable_consumer`, `consumer_start_retry_delays`, `connect_nats`, `log_consumer_connect_retry`, `log_consumer_setup_retry`, `log_consumer_stream_check_failure`, `CONSUMER_START_RETRY_FIRST_SECONDS`, `CONSUMER_START_RETRY_MAX_SECONDS`) \
  Pinned by: `services/integration/tests/test_nats_connect_real_client.py` (`test_start_nats_consumer_returns_when_broker_is_down`, `test_a_broker_that_comes_up_late_starts_the_consumers_without_a_restart`); `services/integration/tests/test_nats_consumer_lifecycle.py` (`test_start_nats_consumer_connection_failure_is_swallowed`, `test_start_nats_consumer_stream_ensure_failure_still_starts_both_consumers`, `test_reservations_setup_failure_is_not_called_a_connect_failure`, `test_health_setup_failure_leaves_the_reservations_consumer_running`, `test_a_cancelled_start_propagates_the_cancellation`); `services/common/tests/test_durable_consumer_runtime.py` (`test_the_retry_waits_double_from_the_first_delay_up_to_the_cap`, `test_a_failed_connect_is_retried_with_backoff_until_it_connects`, `test_the_retry_wait_never_exceeds_the_cap`, `test_a_different_failure_class_is_logged_again`, `test_a_failed_setup_retries_only_the_durables_not_running`, `test_an_attempt_that_makes_progress_restarts_the_backoff`, `test_a_cancelled_inline_attempt_propagates_and_leaves_no_retry`, `test_a_setup_failure_is_logged_once_per_durable`, `test_a_stream_check_failure_is_logged_once_per_stream`, `test_a_reminder_is_logged_at_the_interval_until_the_start_succeeds`, `test_only_a_retried_connect_is_quieted`); `services/common/tests/test_consumer_startup_logs.py` (`test_stream_check_failure_wording`, `test_setup_and_stream_check_lines_add_only_an_integer_err_code`); `tests/integration/test_consumer_start_retry_live.py` (`test_consumers_started_while_nats_was_down_start_when_it_returns`)
- **INTEG-CONSUME-4.** On a migration-managed schema missing a model table, the consumers
  start only once the tables exist, so events wait on the stream. \
  Enforced in: `services/integration/app/main.py` (`lifespan`); `services/common/herd_common/consumer_schema_gate.py` (`start_consumer_when_schema_ready`) \
  Pinned by: `services/common/tests/test_consumer_schema_gate.py` (`test_gated_defers_then_starts_when_table_appears`, `test_managed_schema_with_no_drift_starts_immediately`); `services/integration/tests/test_lifespan_schema.py` (`test_a_fresh_database_gets_the_tables_and_the_chain_head_before_the_consumer`, `test_a_database_stamped_by_a_newer_build_refuses_the_start`, `test_a_pending_consumer_gate_is_ended_at_shutdown_without_starting_it`)
- **INTEG-CONSUME-5.** While a fetched message is handled, it gets an in-progress signal
  every half of `ack_wait`, so a fan-out longer than `ack_wait` is not redelivered to a
  peer consumer while it runs. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`start_nats_consumer`, `NATS_ACK_WAIT_SECONDS`); `services/common/herd_common/jetstream.py` (`process_durable_batch`, `process_batch_with_heartbeat`, `heartbeat_interval`) \
  Pinned by: `services/integration/tests/test_nats_consumer_heartbeat.py` (`test_running_handler_is_heartbeated_then_stops_after_ack`, `test_heartbeat_interval_is_below_ack_wait`); `services/integration/tests/test_nats_consumer_lifecycle.py` (`test_started_consumer_loop_heartbeats_a_slow_handler`); `services/common/tests/test_durable_consumer_runtime.py` (`test_the_batch_heartbeats_at_half_the_ack_wait_it_is_handed`); `tests/integration/test_webhook_slow_receiver_live.py` (`test_slow_receiver_gets_the_event_exactly_once`)
- **INTEG-CONSUME-6.** A body that is valid JSON but not an object (`null`, a number, a
  string, a boolean, a list) is poison, handled as INTEG-CONSUME-7 handles a body that is
  not JSON: published to the subscription's dead-letter subject and acked, logged
  `nats_poison_message`, before any handler runs. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`process_message`); `services/common/herd_common/jetstream.py` (`process_durable_message`, `decode_event_object`) \
  Pinned by: `services/integration/tests/test_nats_consumer.py` (`test_process_message_non_object_json_goes_to_dlq`); `services/common/tests/test_jetstream.py` (`test_decode_event_object_accepts_only_json_objects`); `tests/integration/test_dlq_and_idempotency.py` (`test_non_object_json_event_is_dead_lettered_by_each_consumer`)
- **INTEG-CONSUME-7.** A body that is not JSON is published to the subscription's
  dead-letter subject (`herd.reservations.dlq.integration` or
  `herd.health.dlq.integration`) and acked, logged `nats_poison_message`. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`process_message`, `NATS_DLQ_SUBJECT`, `HEALTH_DLQ_SUBJECT`); `services/common/herd_common/jetstream.py` (`process_durable_message`) \
  Pinned by: `services/integration/tests/test_nats_consumer.py` (`test_process_message_poison_goes_to_dlq`, `test_process_message_poison_health_message_routes_to_health_dlq`); `services/integration/tests/test_nats_consumer_lifecycle.py` (`test_consumer_loop_passes_health_dlq_subject_for_health_subscription`)
- **INTEG-CONSUME-8.** A handler error before the fifth delivery naks with a delay from
  `NATS_NAK_BACKOFF_SECONDS`, logged `nats_message_nak`; at the fifth delivery the
  message is dead-lettered and acked, logged `nats_dlq_exhausted`. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`process_message`, `NATS_NAK_BACKOFF_SECONDS`); `services/common/herd_common/jetstream.py` (`process_durable_message`, `nak_delay`) \
  Pinned by: `services/integration/tests/test_nats_consumer.py` (`test_process_message_nak_on_transient_error`, `test_process_message_nak_on_transient_error_first_delivery`, `test_process_message_dlq_on_max_deliver_exhausted`, `test_process_message_max_deliver_exhausted_health_routes_to_health_dlq`)
- **INTEG-CONSUME-9.** A dead-lettered message is published to the dead-letter subject
  before it is acked; a failed dead-letter publish is logged and the message is still
  acked. \
  Enforced in: `services/common/herd_common/jetstream.py` (`publish_to_dlq`, `process_durable_message`) \
  Pinned by: `services/integration/tests/test_nats_consumer.py` (`test_process_message_dlq_publish_failure_does_not_propagate`, `test_process_message_dlq_publish_failure_on_exhaustion_still_acks`); `services/common/tests/test_durable_consumer_runtime.py` (`test_dead_lettering_publishes_before_it_acks`)
- **INTEG-CONSUME-10.** A handler that returns acks the message. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`process_message`); `services/common/herd_common/jetstream.py` (`process_durable_message`) \
  Pinned by: `services/integration/tests/test_nats_consumer.py` (`test_process_message_acks_on_success`)
- **INTEG-CONSUME-11.** Shutdown cancels the start retry first, then both loops, and
  closes the connection; a close failure is logged. A loop stopped mid-message leaves
  that message unsettled, so the broker redelivers it after `ack_wait`, and the stop
  does not wait for the handler. \
  Enforced in: `services/integration/app/services/nats_consumer.py` (`stop_nats_consumer`); `services/common/herd_common/jetstream.py` (`stop_durable_consumer`) \
  Pinned by: `services/integration/tests/test_nats_consumer_lifecycle.py` (`test_stop_nats_consumer_cancels_both_tasks_and_closes_connection`, `test_stop_nats_consumer_close_failure_is_swallowed`); `services/integration/tests/test_nats_connect_real_client.py` (`test_start_nats_consumer_returns_when_broker_is_down`); `services/common/tests/test_durable_consumer_runtime.py` (`test_stop_with_no_message_in_flight_stops_every_loop_and_closes`, `test_stop_mid_message_neither_settles_it_nor_hangs`, `test_stop_during_a_retry_wait_returns_and_nothing_connects_after`, `test_stop_during_a_retried_connect_returns_with_nothing_running`)

**Out of scope.** The shared helpers' own behavior (`operations-and-observability.md`).

### 8.6 Test delivery sink

**What it does.** On the development and test stack only, the integration service hosts
a receiver that accepts a delivery made inside the stack network, can answer slowly, and
counts arrivals for an admin, so the live tests can prove a delivery arrives exactly once.

**Surfaces.** `test_sink_router` in `services/integration/app/routers/webhooks.py`,
registered by `services/integration/app/main.py`; `docker-compose.override.yml`.

**Rules.**

- **INTEG-SINK-1.** The two sink routes exist only when `WEBHOOK_TEST_SINK_ENABLED` is
  true, which only `docker-compose.override.yml` sets, and neither appears in the
  OpenAPI document. \
  Enforced in: `services/integration/app/main.py` (`webhook_test_sink_enabled`); `docker-compose.override.yml` (`WEBHOOK_TEST_SINK_ENABLED`) \
  Pinned by: `services/integration/tests/test_webhooks_router_direct.py` (`test_sink_routes_stay_out_of_the_published_schema`, `test_the_sink_is_served_only_when_the_setting_enables_it`)
- **INTEG-SINK-2.** `POST /webhooks/echo` takes no token (its sender is integration's
  own delivery worker, which sends only the signing headers) but accepts only a request
  made inside the stack network: a request carrying `X-Forwarded-For` or `X-Real-Ip`,
  which Traefik adds to every request it forwards, arrived through the gateway and is
  refused with 403 `The test sink accepts deliveries from inside the stack network only`
  before its body is read or counted, logged with action `webhook_sink_gateway_refused`
  (#1107). An accepted POST answers 200 `{"ok": true, "received_bytes": N}`, after
  sleeping `delay_ms` milliseconds clamped into 0 to 10000 (none when it is not given). \
  Enforced in: `services/integration/app/routers/webhooks.py` (`echo_receiver`, `_arrived_through_gateway`, `SINK_GATEWAY_REFUSED_DETAIL`, `SINK_MAX_DELAY_MS`) \
  Pinned by: `services/integration/tests/test_webhooks_router_direct.py` (`test_echo_receiver_reports_received_byte_count`, `test_echo_receiver_delay_ms_sleeps_and_is_clamped`, `test_echo_receiver_refuses_a_request_that_came_through_the_gateway`, `test_echo_receiver_accepts_a_direct_in_network_delivery`, `test_echo_receiver_answers_without_sleeping_when_no_delay_is_asked`); `tests/integration/test_webhooks_flow.py` (`test_echo_sink_is_closed_through_the_gateway`, `test_webhook_delivered_exactly_once`)
- **INTEG-SINK-3.** The sink counts each arrival by the body's string `event_id` before
  any delay, keeps at most 1000 ids (oldest dropped), ignores bodies without one, and
  records the distinct `X-HERD-Signature` values each id arrived with, in arrival order,
  at most 16 per id (oldest dropped, and dropped with the id). `GET
  /webhooks/echo/hits?event_id` answers `{event_id, count, signatures}` to an admin or
  superadmin only (INTEG-HOOK-1's gate; any other role is 403, no token is refused)
  (#1107, #1106). \
  Enforced in: `services/integration/app/routers/webhooks.py` (`_record_sink_hit`, `echo_hits`, `require_admin`, `_SINK_HITS_MAX_KEYS`, `_SINK_SIGNATURES_MAX_PER_EVENT`) \
  Pinned by: `services/integration/tests/test_webhooks_router_direct.py` (`test_echo_receiver_counts_arrivals_per_event_id`, `test_echo_receiver_records_each_distinct_signature_per_event_id`, `test_echo_receiver_accepts_a_direct_in_network_delivery`, `test_echo_receiver_ignores_bodies_without_a_string_event_id`, `test_echo_receiver_hit_table_is_bounded`, `test_echo_hits_requires_an_admin_token`, `test_echo_receiver_keeps_at_most_16_signatures_per_event_id`); `tests/integration/test_webhooks_flow.py` (`test_echo_sink_is_closed_through_the_gateway`, `test_signing_key_lives_in_the_secrets_service`); `tests/integration/test_webhook_slow_receiver_live.py` (`test_slow_receiver_gets_the_event_exactly_once`)
- **INTEG-SINK-4.** The development and test stack pins integration's
  `NATS_ACK_WAIT_SECONDS` to 4, and only integration's, so a live test's slow receiver
  outlasts `ack_wait` inside the test time limit. \
  Enforced in: `docker-compose.override.yml` (`NATS_ACK_WAIT_SECONDS`) \
  Pinned by: `tests/integration/test_nats_consumer_configs_live.py` (`test_consumers_have_real_ack_wait_and_no_backoff`)

**Out of scope.** Any production receiver.

### 8.7 Notification event consumer

**What it does.** Two durable consumers read the reservation and health streams and turn
each event into notifications for the right people, exactly once per person even when an
event is delivered twice.

**Surfaces.** `start_nats_consumer`, `stop_nats_consumer`, `process_message`,
`handle_event`, and `SUBSCRIPTIONS` in
`services/notifications/app/services/nats_consumer.py`, on the shared durable-consumer
runtime of section 8.5 (issue #1350); startup in `services/notifications/app/main.py`.

**Rules.**

- **INTEG-NCONSUME-1.** Two durable pull consumers run: `notifications-consumer` on
  `HERD_RESERVATIONS` filtered to `herd.reservations.*`, and
  `notifications-health-consumer` on `HERD_HEALTH` filtered to `herd.health.*`, each with
  `max_deliver` 5, `ack_wait` `NATS_ACK_WAIT_SECONDS`, and no `backoff`, each created or
  updated before it binds, both dispatching to the same handler. \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`start_nats_consumer`, `SUBSCRIPTIONS`, `NATS_DURABLE`, `HEALTH_DURABLE`, `NATS_MAX_DELIVER`); `services/common/herd_common/jetstream.py` (`run_durable_consumer`) \
  Pinned by: `services/notifications/tests/test_nats_consumer.py` (`test_start_nats_consumer_wires_both_subscriptions`, `test_the_durables_keep_their_server_side_names_and_settings`); `tests/integration/test_nats_consumer_configs_live.py` (`test_consumers_have_real_ack_wait_and_no_backoff`)
- **INTEG-NCONSUME-2.** Each loop fetches one message per pull with a 5 second wait, and
  an unexpected error in a loop is logged without stopping it. \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`start_nats_consumer`, `NATS_FETCH_TIMEOUT_SECONDS`); `services/common/herd_common/jetstream.py` (`run_durable_consumer`, `process_batch_with_heartbeat`) \
  Pinned by: `services/notifications/tests/test_nats_consumer.py` (`test_start_nats_consumer_loop_fetches_one_message_at_a_time`, `test_start_nats_consumer_loop_swallows_unexpected_errors`, `test_start_hands_the_runtime_the_service_settings`); `services/common/tests/test_durable_consumer_runtime.py` (`test_every_fetch_waits_the_fetch_timeout_it_is_handed`, `test_a_fetch_error_pauses_the_fetch_timeout_before_the_next_fetch`)
- **INTEG-NCONSUME-3.** A failed start is logged in the INTEG-CONSUME-3 wording (the
  same shared runtime) and retried in the background the same way, with no restart,
  while the service serves its API (issue #1350); the events wait on their streams and
  are processed once their consumer starts, while they are still within the stream's
  max age (issue #1418). A failed connect lists `notifications-consumer,
  notifications-health-consumer` as not running. A connect that succeeds keeps the
  connection; the reservations durable is set up first, then the health one, a setup
  that raises stops that attempt there and names that durable, its stream, the durables
  not running, and the ones still running, and the retry sets up only the durables not
  running, so a failed health setup leaves the reservations consumer running. A failure
  to ensure a stream is logged and the setup goes on. Each failure line is logged once
  per attempt class, the reminder of OPS-NATS-16 follows while the start keeps failing,
  and every line carries the exception class name only (plus the integer `err_code` of
  a JetStream API error on the setup and stream-check lines); when the retry starts
  every consumer it logs `NATS consumers started (reservations + health)`, and a
  cancellation of the first attempt propagates unlogged and starts no retry. \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`start_nats_consumer`); `services/common/herd_common/jetstream.py` (`run_durable_consumer`, `connect_nats`, `log_consumer_connect_retry`, `log_consumer_setup_retry`, `log_consumer_stream_check_failure`) \
  Pinned by: `services/notifications/tests/test_nats_connect_real_client.py` (`test_start_nats_consumer_returns_when_broker_is_down`, `test_a_broker_that_comes_up_late_starts_the_consumers_without_a_restart`); `services/notifications/tests/test_nats_consumer.py` (`test_start_nats_consumer_swallows_connect_failure`, `test_start_nats_consumer_tolerates_add_stream_failure`, `test_reservations_setup_failure_is_not_called_a_connect_failure`, `test_health_setup_failure_leaves_the_reservations_consumer_running`, `test_a_cancelled_start_propagates_the_cancellation`); `tests/integration/test_consumer_start_retry_live.py` (`test_consumers_started_while_nats_was_down_start_when_it_returns`)
- **INTEG-NCONSUME-4.** On a migration-managed schema missing a model table, the
  consumers start only once the tables exist. \
  Enforced in: `services/notifications/app/main.py` (`lifespan`); `services/common/herd_common/consumer_schema_gate.py` (`start_consumer_when_schema_ready`) \
  Pinned by: `services/common/tests/test_consumer_schema_gate.py` (`test_gated_defers_then_starts_when_table_appears`, `test_managed_schema_with_no_drift_starts_immediately`)
- **INTEG-NCONSUME-5.** While a fetched message is handled, it gets an in-progress signal
  every half of `ack_wait`, so a slow outbound channel does not cause a redelivery. \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`start_nats_consumer`, `NATS_ACK_WAIT_SECONDS`); `services/common/herd_common/jetstream.py` (`process_durable_batch`, `process_batch_with_heartbeat`, `heartbeat_interval`) \
  Pinned by: `services/notifications/tests/test_nats_consumer_heartbeat.py` (`test_running_handler_is_heartbeated_then_stops_after_ack`, `test_heartbeat_interval_is_below_ack_wait`); `services/notifications/tests/test_nats_consumer.py` (`test_started_consumer_loop_heartbeats_a_slow_handler`)
- **INTEG-NCONSUME-6.** A body that is valid JSON but not an object is poison, handled as
  INTEG-NCONSUME-7 handles a body that is not JSON: dead-lettered and acked, logged
  `nats_poison_message`, before any handler runs. \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`process_message`); `services/common/herd_common/jetstream.py` (`process_durable_message`, `decode_event_object`) \
  Pinned by: `services/notifications/tests/test_nats_consumer.py` (`test_process_message_non_object_json_goes_to_dlq`); `tests/integration/test_dlq_and_idempotency.py` (`test_non_object_json_event_is_dead_lettered_by_each_consumer`)
- **INTEG-NCONSUME-7.** A body that is not JSON is published to
  `herd.reservations.dlq.notifications` or `herd.health.dlq.notifications` and acked,
  logged `nats_poison_message`. \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`process_message`, `NATS_DLQ_SUBJECT`, `HEALTH_DLQ_SUBJECT`); `services/common/herd_common/jetstream.py` (`process_durable_message`) \
  Pinned by: `services/notifications/tests/test_nats_consumer.py` (`test_process_message_poison_goes_to_dlq`, `test_process_message_poison_publishes_to_notifications_dlq_subject`, `test_consumer_loop_passes_health_dlq_subject_for_health_subscription`)
- **INTEG-NCONSUME-8.** A handler error before the fifth delivery naks with a delay from
  `NATS_NAK_BACKOFF_SECONDS`; at the fifth the message is dead-lettered and acked. A
  database refusal of a value of the row is the exception (INTEG-NCONSUME-13). \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`process_message`, `NATS_NAK_BACKOFF_SECONDS`); `services/common/herd_common/jetstream.py` (`process_durable_message`, `nak_delay`) \
  Pinned by: `services/notifications/tests/test_nats_consumer.py` (`test_process_message_nak_on_transient_error`, `test_process_message_nak_on_transient_error_third_delivery`, `test_process_message_dlq_on_max_deliver_exhausted`, `test_process_message_max_deliver_publishes_to_notifications_dlq_subject`)
- **INTEG-NCONSUME-9.** A dead-lettered message is published to the dead-letter subject
  before it is acked; a failed dead-letter publish is logged and the message is still
  acked; a handler that returns acks. \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`process_message`); `services/common/herd_common/jetstream.py` (`publish_to_dlq`, `process_durable_message`) \
  Pinned by: `services/notifications/tests/test_nats_consumer.py` (`test_process_message_dlq_publish_failure_does_not_propagate`, `test_process_message_ack_on_success`); `services/common/tests/test_durable_consumer_runtime.py` (`test_dead_lettering_publishes_before_it_acks`)
- **INTEG-NCONSUME-10.** The dedupe key is the payload's `event_id`, else
  `<stream>:<sequence>`, else none. \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`process_message`); `services/common/herd_common/outbox.py` (`event_dedupe_key`) \
  Pinned by: `services/notifications/tests/test_nats_consumer.py` (`test_dedupe_key_prefers_payload_event_id`, `test_dedupe_key_falls_back_to_stream_and_sequence`, `test_dedupe_key_none_when_no_event_id_and_no_sequence`)
- **INTEG-NCONSUME-11.** The key is stamped on every recipient's message, so a
  redelivery, or a republish under a new sequence with the same `event_id`, yields one
  notification per recipient. \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`handle_event`) \
  Pinned by: `services/notifications/tests/test_nats_consumer.py` (`test_redelivered_message_creates_one_notification`, `test_republished_event_same_id_new_sequence_dedupes_to_one`); `services/notifications/tests/test_functional_dispatch_path.py` (`test_full_fanout_then_redelivery_is_idempotent`)
- **INTEG-NCONSUME-12.** An error raised while reading a recipient's preferences
  propagates, so the message naks and is retried. \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`_dispatch`) \
  Pinned by: `services/notifications/tests/test_nats_consumer.py` (`test_handle_event_propagates_prefs_client_failure`, `test_process_message_naks_when_prefs_client_fails`)

- **INTEG-NCONSUME-13.** A recipient's channel write that the database refuses for a
  value of the row (SQLSTATE class 22, such as 22001 for a value longer than its column,
  read by `herd_common.db_refusal.is_data_exception` through `sqlstate_of`, never from
  the error's text) costs only that channel of that recipient: it is logged
  `notification_refused_by_database` with the channel, the user id, the event name, and
  the SQLSTATE, and the recipient's other channels and every other recipient are still
  delivered. Then the handler raises `PermanentMessageError` with the fixed text
  `the database refused a value built from this message`, and the shared runtime
  publishes the message to the dead-letter subject and acks it on that delivery, logged
  `nats_dlq_permanent`, instead of retrying it as INTEG-NCONSUME-8 does: the same values
  are refused on every delivery (#1822). Any other error is raised at once as before, so
  a recipient after it waits for the redelivery. \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`_dispatch`, `handle_event`, `REFUSED_BY_DATABASE_TEXT`); `services/common/herd_common/db_refusal.py` (`is_data_exception`, `sqlstate_of`, `DATA_EXCEPTION_CLASS`); `services/common/herd_common/jetstream.py` (`PermanentMessageError`, `process_durable_message`) \
  Pinned by: `services/notifications/tests/test_nats_consumer.py` (`test_a_refused_write_costs_only_that_recipients_channel`, `test_every_data_exception_is_permanent`, `test_another_database_error_propagates_at_once`, `test_a_refused_delivery_is_dead_lettered_on_its_first_delivery`); `services/notifications/tests/test_notification_title_width_live_pg.py` (`test_a_refused_in_app_row_is_read_as_a_data_exception`, `test_a_refused_recipient_leaves_the_next_recipients_rows_committed`); `services/common/tests/test_db_refusal.py` (`test_every_class_22_sqlstate_is_a_data_exception`, `test_another_sqlstate_is_not_a_data_exception`, `test_no_sqlstate_from_the_driver_is_not_a_data_exception`); `services/common/tests/test_durable_consumer_runtime.py` (`test_a_permanent_failure_is_dead_lettered_on_the_delivery_it_is_raised`)

**Out of scope.** The shared helpers' own behavior (`operations-and-observability.md`).

### 8.8 Event routing

**What it does.** A reservation's owner is told when it goes live, changes in a way that
matters, is cancelled, completes, fails, or is about to end, and when its wiring was
not set up.

**Surfaces.** `build_messages` in `services/notifications/app/services/event_router.py`.

**Rules.**

- **INTEG-ROUTE-1.** `reservation.created`, `cancelled`, `completed`, and
  `expiring_soon` each produce one message for the payload's `user_id`, titled
  `Reservation confirmed`, `Reservation cancelled`, `Reservation completed`, and
  `Reservation expiring soon`, with a body naming the device count (`no devices`,
  `1 device`, `N devices`) and, where the event has one, the end time in the form
  INTEG-ROUTE-7 states. \
  Enforced in: `services/notifications/app/services/event_router.py` (`build_messages`, `_RENDERERS`, `_device_summary`) \
  Pinned by: `services/notifications/tests/test_event_router.py` (`test_created_event_produces_single_message`, `test_expiring_soon_event_produces_single_message`, `test_cancelled_and_completed_events_emit`, `test_created_event_zero_devices`); `tests/integration/test_notifications_flow.py` (`test_reservation_created_produces_in_app_notification`); `tests/integration/test_notification_channels_flow.py` (`test_expiring_soon_reminder_produces_single_notification`)
- **INTEG-ROUTE-2.** Every other event name produces nothing and the message is acked:
  `reservation.provision_requested` and `reservation.wiring_changed` included. \
  Enforced in: `services/notifications/app/services/event_router.py` (`build_messages`, `_RENDERERS`) \
  Pinned by: `services/notifications/tests/test_event_router.py` (`test_unknown_event_is_skipped`, `test_other_unrendered_reservation_events_are_still_skipped`)
- **INTEG-ROUTE-3.** `reservation.updated` produces a message only when devices were
  added or removed or the end time changed (the `end_time_changed` flag, or for an older
  payload without it, a non-empty `end_time`). \
  Enforced in: `services/notifications/app/services/event_router.py` (`_should_emit_update`, `_end_time_changed`) \
  Pinned by: `services/notifications/tests/test_event_router.py` (`test_updated_event_with_no_material_change_skips`, `test_updated_metadata_only_with_unchanged_end_time_skips`, `test_updated_event_with_changed_end_time_emits`, `test_updated_event_with_added_devices_emits`)
- **INTEG-ROUTE-4.** A reservation event with no `user_id`, or one that is not a UUID,
  produces nothing; the second is logged `event_invalid_user_id`. \
  Enforced in: `services/notifications/app/services/event_router.py` (`build_messages`) \
  Pinned by: `services/notifications/tests/test_event_router.py` (`test_missing_user_id_is_skipped`, `test_invalid_user_id_is_skipped`)
- **INTEG-ROUTE-5.** A message's `data` is a copy of the whole event payload, and it is
  stored with the notification and returned by the list. \
  Enforced in: `services/notifications/app/services/event_router.py` (`build_messages`) \
  Pinned by: `services/notifications/tests/test_event_router.py` (`test_created_event_produces_single_message`)

- **INTEG-ROUTE-6.** `reservation.failed` produces one message for the payload's
  `user_id`, titled `Reservation failed`, with the body `Reservation <first eight
  characters of the id> for <device count> failed.` (`Reservation for <device count>
  failed.` when the payload has no `reservation_id`); in the app and in email the
  reservation is named by its purpose first (INTEG-ROUTE-10). The text is built from the
  purpose, the id, and the device count only, so no upstream error text reaches any
  channel (#1077). The event
  key is in `DEFAULT_EVENT_TYPES`, so it is on unless the user stored it off, including
  for a user whose stored preferences predate the key (INTEG-PREFS-1). \
  Enforced in: `services/notifications/app/services/event_router.py` (`_render_failed`, `_reservation_label`, `_RENDERERS`); `services/notifications/app/schemas/preferences.py` (`DEFAULT_EVENT_TYPES`, `with_defaults`) \
  Pinned by: `services/notifications/tests/test_event_router.py` (`test_failed_event_notifies_the_owner`, `test_failed_event_text_carries_no_upstream_error_text`, `test_failed_event_without_reservation_id_still_notifies`, `test_failed_event_without_user_id_is_skipped`); `services/notifications/tests/test_preferences.py` (`test_stored_preferences_predating_the_key_receive_it_on`, `test_explicit_opt_out_of_failed_is_kept`); `services/notifications/tests/test_preferences_client.py` (`test_preferences_predating_reservation_failed_read_it_as_on`); `services/notifications/tests/test_nats_consumer.py` (`test_handle_event_delivers_failed_under_preferences_predating_the_key`, `test_handle_event_failed_respects_opt_out`); `services/notifications/tests/test_router.py` (`test_get_preferences_predating_failed_reads_it_on`); `services/notifications/tests/test_preferences_through_user_profile.py` (`test_put_preferences_predating_failed_writes_it_on`); `tests/integration/test_reservation_failed_notification.py` (`test_failed_reservation_notifies_owner_in_app`)
- **INTEG-ROUTE-7.** The end time in the `reservation.created`, `reservation.updated`,
  and `reservation.expiring_soon` bodies is the UTC instant the payload's ISO 8601
  `end_time` names, written `YYYY-MM-DD HH:MM UTC` with seconds and fractions dropped,
  whatever offset the value carries (#1564); for a year before 1000 the year is written
  by `strftime("%Y")`, which on Python 3.12 has no leading zeros. A value with no offset
  is taken as UTC, never as the host's zone. A missing, empty, or non-string `end_time`
  reads `unknown end`; a non-empty string that does not parse, or whose instant falls
  outside the years 1 to 9999 in UTC, is written unchanged. None of these raises, so the message is still delivered and
  acked. \
  Enforced in: `services/notifications/app/services/event_router.py` (`_format_end_time`); `services/common/herd_common/timeutil.py` (`to_utc_instant`) \
  Pinned by: `services/notifications/tests/test_event_router.py` (`test_format_end_time_renders_the_utc_instant`, `test_format_end_time_ignores_the_host_zone`, `test_format_end_time_returns_an_unusable_string_unchanged`, `test_format_end_time_missing_or_non_string_is_unknown_end`, `test_every_end_time_message_states_the_utc_instant`, `test_unusable_end_time_still_notifies`); `services/notifications/tests/test_functional_dispatch_path.py` (`test_stored_end_time_text_is_the_utc_instant_and_bad_values_ack`)

- **INTEG-ROUTE-8.** `reservation.wiring_refused` produces one message for the
  payload's `user_id`, titled `Wiring not set up`, with the body `Reservation <first
  eight characters of the id> is active, but its wiring was not set up: <cause>
  <next>`; in the app and in email the reservation is named by its purpose first
  (INTEG-ROUTE-10). The cause is `a port it needs is in use by another active booking.` for the
  reason `port_claimed`, `its topology uses a device that is not in the reservation.`
  for `device_not_in_reservation`, `the topology it was booked from was deleted.` for
  `topology_gone`, and `its topology could not be wired as drawn.` for
  `other` and for any other value, a non-string included. The next sentences are `HERD
  keeps trying in the background. When the ports it needs are free, HERD starts setting
  up its wiring by itself and tells you. You have nothing to do.` (`WIRING_RETRYING_TEXT`;
  the telling is INTEG-ROUTE-9) only for `port_claimed` with `retrying` the JSON
  boolean true, and `Open its Wiring tab to see what to do.` otherwise. The text is
  built from the purpose, the id, the reason, and that flag only, so no port, device, other booking,
  or upstream text reaches any channel (`reservations.md` RES-FORK-23). The event key is
  in `DEFAULT_EVENT_TYPES`, on unless the user stored it off, including for stored
  preferences that predate it (INTEG-PREFS-1). \
  Enforced in: `services/notifications/app/services/event_router.py` (`_render_wiring_refused`, `_WIRING_REFUSAL_CAUSES`, `WIRING_RETRYING_TEXT`, `_RENDERERS`); `services/notifications/app/schemas/preferences.py` (`DEFAULT_EVENT_TYPES`, `with_defaults`) \
  Pinned by: `services/notifications/tests/test_event_router.py` (`test_wiring_refused_event_tells_the_owner_the_fixed_cause`, `test_wiring_refused_event_reads_any_other_value_as_the_plainest_text`, `test_wiring_refused_text_carries_nothing_but_the_fixed_words`, `test_wiring_refused_without_a_user_id_is_skipped`); `services/notifications/tests/test_preferences.py` (`test_wiring_refused_is_a_default_event_type`, `test_stored_preferences_predating_the_wiring_key_receive_it_on`, `test_explicit_opt_out_of_wiring_refused_is_kept`); `services/notifications/tests/test_functional_dispatch_path.py` (`test_a_wiring_refusal_reaches_its_owner_once_in_app_and_honors_the_opt_out`); `frontend/src/test/pages/SettingsPage.test.tsx` (`shows the wiring refusal event on by default and sends an opt-out explicitly`); `tests/integration/test_reservation_fork_flow.py` (`test_a_port_claimed_at_activation_is_wired_after_the_holder_ends`)
- **INTEG-ROUTE-9.** `reservation.wiring_unblocked` produces one message for the
  payload's `user_id`, titled `Wiring no longer blocked`, with the body `Reservation
  <first eight characters of the id> is no longer blocked: HERD is now setting up its
  wiring. Its Wiring tab shows the progress.` (`Reservation is no longer blocked: ...`
  when the id is missing); in the app and in email the reservation is named by its
  purpose first (INTEG-ROUTE-10). It says the wiring is being set up, never that it is set up:
  the event marks cabling accepting the fork, and execution builds the wiring after it
  (`reservations.md` RES-FORK-25). The text is built from the purpose and the id alone, so no
  reason, port, device, other booking, or upstream text reaches any channel, whatever else the
  payload holds; a missing or malformed `user_id` produces nothing (INTEG-ROUTE-1). It
  has no preference of its own: the owner's `reservation.wiring_refused` choice decides
  it (INTEG-PREFS-11). \
  Enforced in: `services/notifications/app/services/event_router.py` (`_render_wiring_unblocked`, `WIRING_UNBLOCKED_TITLE`, `_RENDERERS`, `build_messages`) \
  Pinned by: `services/notifications/tests/test_event_router.py` (`test_wiring_unblocked_tells_the_owner_their_wiring_is_being_set_up`, `test_wiring_unblocked_text_carries_nothing_but_the_fixed_words`, `test_wiring_unblocked_without_a_usable_owner_is_skipped`, `test_wiring_unblocked_without_a_reservation_id_still_reads`); `services/notifications/tests/test_functional_dispatch_path.py` (`test_a_cleared_refusal_reaches_its_owner_once_under_the_refusal_choice`); `tests/integration/test_reservation_fork_flow.py` (`test_a_port_claimed_at_activation_is_wired_after_the_holder_ends`)
- **INTEG-ROUTE-10.** The three texts that name a reservation (INTEG-ROUTE-6, 8, and 9)
  name it, in the app and in email, as `Reservation "<purpose>" (<first eight characters
  of the id>)`, where the rules above write `Reservation <first eight characters of the
  id>` (issue #2153). The reader is the owner, so the owner's name is left out. The
  purpose is read from reservations when the text is built (`POST /internal/names`,
  RES-INTERNAL-9), never carried in the event, whose every consumer, the registered
  webhooks included, would then receive it. It is one line of at most 120 characters
  (`purpose_as_name`: white space runs become one space, control characters and explicit
  direction controls are dropped, a longer text ends in `...`, and one that would show
  only white space and format characters counts as none), sent as plain text. One
  such event costs at most one read on each delivery of its message and every other event
  none; the read has 2 seconds in all, is never retried, and fails open: with no usable
  answer, no reservation, no purpose, or a reservation whose owner is not the
  recipient, the text is the one with the short id alone, and the notification is still
  delivered. The consumer handles one message at a time, so a read that got no answer (a
  timeout, or a connection that failed or broke) is followed by a pause of 30 seconds in
  that process (`NamesReadPause`), in which such an event makes no read and takes the text
  with the short id alone; the first one after the pause reads again. While reservations
  does not answer, these reads therefore hold the stream for at most 2 seconds, then not
  at all for 30, however many events wait. An answer of any kind, an error status
  included, starts no pause: the next read may name its reservation. The chat and webhook channels, whose readers may not see the reservation,
  always send the text with the short id alone, and the stored `data` never holds the
  purpose. A notification stored before this rule keeps its text. \
  Enforced in: `services/notifications/app/services/event_router.py` (`_purpose_for_owner`, `_names_read_pause`, `_NAMES_ITS_RESERVATION`, `_reservation_label`, `build_messages`); `services/notifications/app/services/dispatchers/base.py` (`DispatchMessage`); `services/common/herd_common/reservation_names.py` (`fetch_reservation_names`, `NamesReadPause`, `purpose_as_name`) \
  Pinned by: `services/notifications/tests/test_reservation_purpose_in_text.py` (`test_the_owner_reads_the_purpose_then_the_short_id`, `test_one_bounded_read_with_the_internal_token`, `test_an_event_whose_text_names_no_reservation_reads_nothing`, `test_without_a_purpose_the_text_is_the_short_id_alone`, `test_an_unreachable_reservations_costs_the_purpose_and_nothing_else`, `test_a_read_that_hangs_is_given_up_at_the_deadline`, `test_a_burst_of_failures_reads_once_for_each_and_never_again`, `test_a_burst_while_reservations_does_not_answer_reads_once_until_the_pause_ends`, `test_an_answer_that_names_nothing_starts_no_pause`, `test_the_longest_purpose_leaves_a_body_its_column_holds`, `test_the_bell_and_the_email_say_the_purpose_and_no_shared_channel_does`); `services/common/tests/test_reservation_names.py` (`test_a_purpose_as_a_name_is_one_bounded_line`, `test_any_failure_is_no_name_one_warning_and_no_second_try`, `test_a_read_with_no_answer_pauses_the_next_ones_then_one_tries_again`, `test_a_read_that_got_an_answer_starts_no_pause`, `test_the_whole_read_has_one_deadline`); `tests/integration/test_reservation_failed_notification.py` (`test_failed_reservation_notifies_owner_in_app`); `tests/e2e/test_notifications_bell.py` (`test_the_bell_names_a_failed_reservation_by_its_purpose`)

**Out of scope.** When reservations stages each event (`reservations.md`, section 6).

### 8.9 Device health fan-out

**What it does.** When a polled device becomes unhealthy or recovers, every admin and
everyone with a live reservation on it is told.

**Surfaces.** `_build_health_messages` in
`services/notifications/app/services/event_router.py`; `resolve_health_recipients` and
`AdminListClient` in `services/notifications/app/services/health_recipients.py`.

**Rules.**

- **INTEG-HEALTH-1.** A `device.health_transition` produces one message for each user in
  the union of the admins (auth's admin list) and the users holding an `ACTIVE`
  reservation on the device (reservations' active-users lookup, RES-INTERNAL-4 in
  `reservations.md`), each user once, admins first. \
  Enforced in: `services/notifications/app/services/health_recipients.py` (`resolve_health_recipients`); `services/notifications/app/services/event_router.py` (`_build_health_messages`) \
  Pinned by: `services/notifications/tests/test_health_recipients.py` (`test_resolver_returns_deduped_union`); `services/notifications/tests/test_event_router_health.py` (`test_bad_news_event_fans_out_to_all_recipients`); `tests/integration/test_health_alerting_flow.py` (`test_bad_news_event_reaches_admin_in_app`, `test_active_reservation_holder_also_receives`)
- **INTEG-HEALTH-2.** A `recovery` transition is titled `Device <name> recovered`; any
  other is titled `Device <name> unhealthy` and names the consecutive failure count; a
  missing `device_name` reads `device`. The title always fits `notifications.title`
  (`varchar(256)`, `TITLE_MAX_LENGTH`, read from the model), by decision rather than a
  wider column (#1822): a name too long to fit beside the fixed text (more than 239
  characters, where inventory takes 255) is cut to the longest prefix that fits with
  `...` after it, so the title is exactly 256 characters; a name that fits is kept
  whole. Characters are counted as PostgreSQL counts a `varchar`, in code points, so a
  cut never splits one. The body keeps the whole name; its widest value is within its
  column (`tests/unit/test_derived_column_widths.py`). \
  Enforced in: `services/notifications/app/services/event_router.py` (`_render_health_transition`, `_health_title`, `TITLE_MAX_LENGTH`, `CUT_NAME_MARKER`) \
  Pinned by: `services/notifications/tests/test_event_router_health.py` (`test_recovery_event_uses_different_renderer`, `test_event_missing_device_name_falls_back`, `test_title_width_is_read_from_the_model`, `test_every_device_name_length_gives_a_title_within_the_column`, `test_a_name_that_fits_is_kept_whole_and_one_longer_is_cut_with_the_marker`, `test_a_cut_never_splits_a_character_outside_the_basic_plane`); `services/notifications/tests/test_notification_title_width_live_pg.py` (`test_the_longest_title_is_stored_and_the_uncut_one_is_refused`, `test_handle_event_stores_every_recipients_row_for_the_longest_name`); `tests/unit/test_derived_column_widths.py` (`test_a_templated_sentence_fits_its_column`, `test_a_cut_to_fit_column_names_the_test_that_pins_the_cut`); `tests/integration/test_health_alerting_flow.py` (`test_recovery_event_reaches_admin_in_app`)
- **INTEG-HEALTH-3.** An event with no `device_id`, or one that is not a UUID, produces
  nothing, logged `health_event_no_device_id` or `health_event_invalid_device_id`. \
  Enforced in: `services/notifications/app/services/event_router.py` (`_build_health_messages`) \
  Pinned by: `services/notifications/tests/test_event_router_health.py` (`test_event_missing_device_id_is_skipped`, `test_event_invalid_device_id_is_skipped`)
- **INTEG-HEALTH-4.** Only an answer from auth is cached, for
  `HEALTH_NOTIFY_ADMIN_CACHE_TTL_SECONDS`: a 200 whose body is a JSON list, an empty one included.
  The empty list a failed fetch answers (INTEG-HEALTH-5) covers only the event that hit
  the failure; it is returned as `Uncached`, nothing is stored, and the next event asks
  auth again. \
  Enforced in: `services/notifications/app/services/health_recipients.py` (`AdminListClient`); `services/common/herd_common/ttl_cache.py` (`SingletonTTLCache`, `Uncached`) \
  Pinned by: `services/notifications/tests/test_health_recipients.py` (`test_admin_list_failure_is_not_cached`, `test_admin_list_missing_token_is_not_cached`, `test_admin_list_empty_answer_is_cached`); `services/common/tests/test_ttl_cache.py` (`test_singleton_uncached_fallback_is_returned_but_not_stored`)
- **INTEG-HEALTH-5.** The admin-list fetch answers an empty list, fail open, on a missing
  internal token, a transport error, a non-200, or a body that is not a JSON list (not
  JSON, nested too deep, or of another type), logged with the reader's fixed reason
  (issue #2256); an entry that is not a UUID string in the canonical spelling, a number
  included, is skipped and the others are kept. \
  Enforced in: `services/notifications/app/services/health_recipients.py` (`AdminListClient`) \
  Pinned by: `services/notifications/tests/test_health_recipients.py` (`test_admin_list_returns_empty_when_token_missing`, `test_admin_list_returns_empty_on_http_error`, `test_admin_list_returns_empty_on_non_200`, `test_admin_list_returns_empty_on_malformed_json`, `test_admin_list_skips_unparseable_ids`); `services/notifications/tests/test_peer_answers_that_cannot_be_used.py` (`test_an_admin_list_that_cannot_be_used_is_empty_and_asked_again`, `test_an_entry_that_is_no_uuid_string_is_skipped_and_the_rest_kept`)
- **INTEG-HEALTH-6.** The active-holder lookup is made per event, uncached, and answers
  an empty list on the same failures, with the same reading of the entries; the admins
  are still told. \
  Enforced in: `services/notifications/app/services/health_recipients.py` (`_fetch_active_reservation_holders`, `HOLDERS_FETCH_TIMEOUT_SECONDS`); `services/common/herd_common/internal_client.py` (`call_service`, `internal_client_lifespan`) \
  Pinned by: `services/notifications/tests/test_health_recipients.py` (`test_holders_returns_empty_when_token_missing`, `test_holders_returns_empty_on_http_error`, `test_holders_returns_empty_on_non_200`, `test_holders_returns_empty_on_malformed_json`, `test_holders_skips_unparseable_ids`); `services/notifications/tests/test_peer_answers_that_cannot_be_used.py` (`test_a_holder_list_that_cannot_be_used_costs_only_the_holders`, `test_an_entry_that_is_no_uuid_string_is_skipped_and_the_rest_kept`)
- **INTEG-HEALTH-7.** With no recipient the event produces nothing and is acked: when
  both lookups fail, the notification is lost, fail open. By decision; see the
  docstring of `services/notifications/app/services/health_recipients.py`. \
  Enforced in: `services/notifications/app/services/event_router.py` (`_build_health_messages`) \
  Pinned by: `services/notifications/tests/test_event_router_health.py` (`test_empty_recipient_list_produces_no_messages`); `services/notifications/tests/test_health_recipients.py` (`test_resolver_returns_empty_when_both_sides_fail`); `tests/integration/test_health_alerting_flow.py` (`test_event_with_no_recipients_drops_silently`)
- **INTEG-HEALTH-8.** The admin list is cached for the TTL, and concurrent misses share
  one in-flight fetch, that fetch's failure included: the callers already queued get the
  answer the first one paid for, so an outage costs one upstream attempt rather than one
  per waiter. A fetch that raises hands its exception to every waiter. The fetch runs as
  its own task and every caller awaits it shielded, so a caller being cancelled gets
  `CancelledError` without cancelling the fetch or the other waiters. Nothing is stored
  for a failure, so a caller arriving after it asks again (INTEG-HEALTH-4). \
  Enforced in: `services/notifications/app/services/health_recipients.py` (`AdminListClient`); `services/common/herd_common/ttl_cache.py` (`SingletonTTLCache`, `_inflight`, `_fetch_and_store`, `_discard`) \
  Pinned by: `services/notifications/tests/test_health_recipients.py` (`test_admin_list_caches_within_ttl`, `test_admin_list_concurrent_callers_fetch_once`, `test_admin_list_refetches_after_invalidate`); `services/common/tests/test_ttl_cache.py` (`test_a_failed_fetch_is_shared_with_the_callers_queued_behind_it`, `test_a_call_arriving_after_a_shared_failure_fetches_again`, `test_singleton_a_failed_fetch_is_shared_with_waiters`, `test_an_exception_in_the_fetch_reaches_every_waiter_and_none_hangs`, `test_cancelling_a_waiter_does_not_cancel_the_shared_fetch`, `test_cancelling_the_leader_still_answers_the_waiters`, `test_the_singleton_shares_a_fetch_without_propagating_cancellation`, `test_the_singleton_answers_a_waiter_when_its_leader_is_cancelled`, `test_an_exception_in_the_singleton_fetch_reaches_every_waiter`, `test_a_failed_fetch_no_one_awaited_is_not_logged_as_unretrieved`)

**Out of scope.** When execution publishes a transition (`operations-and-observability.md`).

### 8.10 In-app notifications

**What it does.** Each user has a list of their own notifications, a count of unread
ones, and can mark one or all read and delete one.

**Surfaces.** The six `/api/notifications/notifications` list and item routes (section
5), `services/notifications/app/routers/notifications.py`;
`services/notifications/app/services/notification_service.py`; the in-app dispatcher
`services/notifications/app/services/dispatchers/in_app.py`.

**Rules.**

- **INTEG-INAPP-1.** The in-app channel stores at most one notification per (user, event
  key): a duplicate insert is rolled back and logged `notification_deduped`; distinct
  users each get a row for the same event; a message with no key is never deduplicated.
  Only a unique violation (SQLSTATE 23505, read through
  `herd_common.db_refusal.sqlstate_of`) is a duplicate: any other integrity refusal (a
  NOT NULL violation, for one) is rolled back and raised, never logged as a duplicate
  (#1822). \
  Enforced in: `services/notifications/app/services/notification_service.py` (`create`); `services/notifications/app/models/notification.py` (`uq_notifications_user_dedupe`); `services/notifications/app/services/dispatchers/in_app.py` (`InAppDispatcher`); `services/common/herd_common/db_refusal.py` (`sqlstate_of`, `UNIQUE_VIOLATION`) \
  Pinned by: `services/notifications/tests/test_in_app_dispatcher.py` (`test_redelivery_is_idempotent`, `test_same_key_different_users_each_get_a_row`, `test_null_dedupe_keys_are_unconstrained`, `test_distinct_dedupe_keys_create_distinct_rows`, `test_only_a_unique_violation_is_a_duplicate`, `test_the_dispatcher_raises_a_refusal_that_is_not_a_duplicate`); `services/notifications/tests/test_notification_title_width_live_pg.py` (`test_only_a_unique_violation_is_a_duplicate_on_postgres`)
- **INTEG-INAPP-2.** Every notification route needs a valid access token and acts only on
  rows whose `user_id` is the caller's `sub` (IAM-CLAIM-3 in `identity-and-access.md`);
  another user's row answers as if absent. \
  Enforced in: `services/notifications/app/routers/notifications.py` (`list_notifications`, `mark_read`, `delete_notification`); `services/notifications/app/services/notification_service.py` (`list_for_user`, `mark_read`, `delete_one`) \
  Pinned by: `services/notifications/tests/test_router.py` (`test_list_unauthenticated`, `test_list_returns_only_caller_notifications`, `test_mark_read_foreign_notification_returns_404`, `test_delete_foreign_returns_404`, `test_caller_id_rejects_non_uuid_subject`)
- **INTEG-INAPP-3.** The list is newest first (notifications created at the same instant
  by id ascending, so pages never overlap or skip, issue #1589) and pages with `limit`
  (1 to 200, default 50) and `offset` (at least 0), not the `skip` other services use.
  The `offset` name and the 200 cap are by decision; see the CHANGELOG entry for issue #597. \
  Enforced in: `services/notifications/app/routers/notifications.py` (`list_notifications`); `services/notifications/app/services/notification_service.py` (`list_for_user`) \
  Pinned by: `services/notifications/tests/test_router.py` (`test_list_handler_returns_items`, `test_list_breaks_created_at_ties_by_id`)
- **INTEG-INAPP-4.** `unread_only` narrows `items` only: `total` is always every
  notification the caller has, and `unread` the caller's unread count. By decision; see
  the docstring of `list_for_user`. \
  Enforced in: `services/notifications/app/services/notification_service.py` (`list_for_user`) \
  Pinned by: `services/notifications/tests/test_router.py` (`test_unread_only_filter`)
- **INTEG-INAPP-5.** The unread count is the caller's notifications with no `read_at`. \
  Enforced in: `services/notifications/app/services/notification_service.py` (`unread_count`) \
  Pinned by: `services/notifications/tests/test_router.py` (`test_unread_count`)
- **INTEG-INAPP-6.** Marking a notification read sets `read_at` and returns the
  notification; an unknown or foreign id is 404 `Notification not found`. \
  Enforced in: `services/notifications/app/services/notification_service.py` (`mark_read`); `services/notifications/app/routers/notifications.py` (`mark_read`) \
  Pinned by: `services/notifications/tests/test_router.py` (`test_mark_read`, `test_mark_read_foreign_notification_returns_404`)
- **INTEG-INAPP-7.** Marking an already read notification read leaves its `read_at`
  unchanged. \
  Enforced in: `services/notifications/app/services/notification_service.py` (`mark_read`) \
  Pinned by: none
- **INTEG-INAPP-8.** Mark all read sets `read_at` on every unread notification of the
  caller and answers `{updated}`, the number changed. \
  Enforced in: `services/notifications/app/services/notification_service.py` (`mark_all_read`) \
  Pinned by: `services/notifications/tests/test_router.py` (`test_mark_all_read`)
- **INTEG-INAPP-9.** Deleting a notification answers 204; an unknown or foreign id is
  404 `Notification not found`. \
  Enforced in: `services/notifications/app/services/notification_service.py` (`delete_one`); `services/notifications/app/routers/notifications.py` (`delete_notification`) \
  Pinned by: `services/notifications/tests/test_router.py` (`test_delete_own`, `test_delete_foreign_returns_404`)

**Out of scope.** Expiry of old notifications: none is deleted except by its owner.

### 8.11 Notification preferences

**What it does.** Each user chooses which channels they hear on and which kinds of event
they hear about; everything is on in the app by default and off everywhere else.

**Surfaces.** `GET` and `PUT /api/notifications/notifications/preferences` (section 5);
`NotificationPreferences` in `services/notifications/app/schemas/preferences.py`;
`PreferencesClient` in `services/notifications/app/services/preferences_client.py`;
`_dispatch` in `services/notifications/app/services/nats_consumer.py`.

**Rules.**

- **INTEG-PREFS-1.** Preferences are stored in user-profile under
  `extras.notifications` and read with the caller's own token. Missing values default:
  `in_app` on, `email`, `chat`, and `webhook` off, and every event in
  `DEFAULT_EVENT_TYPES` on unless stored false; an event name not stored counts as on. \
  Enforced in: `services/notifications/app/routers/notifications.py` (`get_preferences`, `_fetch_prefs_via_jwt`); `services/notifications/app/schemas/preferences.py` (`NotificationPreferences`, `NotificationChannels`, `DEFAULT_EVENT_TYPES`) \
  Pinned by: `services/notifications/tests/test_router.py` (`test_get_preferences_proxies_user_profile`); `services/notifications/tests/test_preferences.py` (`test_none_yields_defaults`, `test_valid_dict_validated_and_filled`); `tests/integration/test_notifications_flow.py` (`test_preferences_round_trip_via_proxy`)
- **INTEG-PREFS-2.** A stored value that is not an object, or fails validation, reads as
  the defaults and is logged. \
  Enforced in: `services/notifications/app/schemas/preferences.py` (`with_defaults`) \
  Pinned by: `services/notifications/tests/test_preferences.py` (`test_non_dict_string_falls_back`, `test_non_dict_list_falls_back`, `test_malformed_channels_falls_back`, `test_malformed_events_falls_back`)
- **INTEG-PREFS-3.** The read and write proxy fail closed: a transport error answers 503
  `user-profile unreachable`, any user-profile status of 400 or above answers 503
  `user-profile error: <status>`, and an answer to a read or a write whose body cannot be
  used gives 503 `user-profile answer could not be read` (issue #2256). A body is usable only
  when it is a JSON object whose `extras` is an object, which user-profile always answers;
  any other, one without `extras` included, is never read as nothing stored. A write reads
  nothing first (INTEG-PREFS-4), so no failed read can make it store the defaults. A write
  that times out, or whose answer cannot be used, may have been stored; sending it again
  stores the same switches. \
  Enforced in: `services/notifications/app/routers/notifications.py` (`_fetch_prefs_via_jwt`, `put_preferences`, `_preferences_in`, `PREFERENCES_UNREADABLE_DETAIL`); `services/notifications/app/services/preferences_client.py` (`read_stored_preferences`); `services/common/herd_common/internal_client.py` (`call_service`, `internal_client_lifespan`) \
  Pinned by: `services/notifications/tests/test_router.py` (`test_get_preferences_returns_503_on_transport_error`, `test_get_preferences_returns_503_on_upstream_4xx`, `test_put_preferences_returns_503_on_transport_error`, `test_put_preferences_returns_503_on_upstream_4xx`); `services/notifications/tests/test_peer_answers_that_cannot_be_used.py` (`test_the_proxy_answers_503`, `test_a_user_with_nothing_stored_still_reads_the_defaults`)
- **INTEG-PREFS-4.** A write is merged where the row is locked (issue #2385): this service
  sends user-profile one `PATCH` that names the switches the body holds and the default of
  every switch, reads nothing first, and answers the preferences user-profile then holds,
  another save's choices included. user-profile keeps every stored switch the body does not
  name, and stores the default of one that is neither stored nor named (OPS-PREF-17), so of
  two writes sent at the same moment both are stored, and of two that name the same switch
  the later one stands. The caller's cached entry is dropped whatever the outcome. A
  user-profile older than issue #2385 ignores the switches: the write is answered 200 with
  the preferences as they were, and stores nothing (docs/OPERATIONS.md has the upgrade order). \
  Enforced in: `services/notifications/app/routers/notifications.py` (`put_preferences`); `services/user-profile/app/services/preferences_service.py` (`_merge_switches`) \
  Pinned by: `services/notifications/tests/test_router.py` (`test_put_preferences_sends_the_switches_the_body_names`, `test_put_preferences_answers_what_user_profile_stored`, `test_put_preferences_drops_the_callers_cached_entry`); `services/notifications/tests/test_preferences_through_user_profile.py` (`test_two_saves_from_one_old_copy_are_both_stored`, `test_a_save_over_stored_settings_no_read_answers_takes_effect`); `tests/integration/test_notification_settings_two_sessions.py` (`test_each_of_two_saves_keeps_what_the_other_stored`, `test_saves_sent_at_the_same_moment_all_land`); `tests/integration/test_notification_channels_flow.py` (`test_channel_preferences_round_trip`)
- **INTEG-PREFS-5.** A write changes only the channels and events its body names, whatever
  else is stored: a channel or an event left out, or a `channels` or `events` that is null,
  empty, or left out, keeps what is stored. A name in `channels` that is no channel is
  ignored; a name in `events` is stored whether or not HERD sends such an event. A channel
  or an event whose value does not read as a boolean, null included, is a 422 and stores
  nothing. A body that names
  every channel is answered and stored as it was before issue #2385; one whose `channels`
  named some, or no known one, used to reset the others to their defaults. \
  Enforced in: `services/notifications/app/routers/notifications.py` (`put_preferences`); `services/notifications/app/schemas/preferences.py` (`NotificationPreferencesUpdate`) \
  Pinned by: `services/notifications/tests/test_router.py` (`test_put_preferences_sends_the_switches_the_body_names`, `test_a_channel_that_is_no_boolean_is_a_422_before_any_call`); `services/notifications/tests/test_preferences_through_user_profile.py` (`test_a_caller_that_sends_every_switch_stores_exactly_what_it_sent`, `test_a_caller_that_sends_every_channel_and_no_event`, `test_a_save_that_names_no_switch_changes_no_choice`, `test_a_name_that_is_no_channel_is_ignored_and_one_that_is_no_event_is_stored`)
- **INTEG-PREFS-6.** Only a usable 200 (INTEG-PREFS-3) from user-profile is cached, for
  `PREFERENCES_CACHE_TTL_SECONDS`. The defaults a failed consumer-side fetch answers
  (INTEG-PREFS-7) cover only the event that hit the failure; they are returned as
  `Uncached`, nothing is stored, and the next event reads the stored preferences again,
  so an opt-out applies from the next event on. \
  Enforced in: `services/notifications/app/services/preferences_client.py` (`PreferencesClient`); `services/common/herd_common/ttl_cache.py` (`TTLCache`, `Uncached`) \
  Pinned by: `services/notifications/tests/test_preferences_client.py` (`test_failed_fetch_is_not_cached_so_an_opt_out_applies_next_call`); `services/common/tests/test_ttl_cache.py` (`test_uncached_fallback_is_returned_but_not_stored`)
- **INTEG-PREFS-7.** The consumer reads preferences through user-profile's internal route
  with the internal token and answers the defaults, fail open, on a transport error, a
  non-200, or a body that cannot be used (INTEG-PREFS-3), so the event is delivered and
  acked rather than retried. The defaults have only the in-app channel on, so a user's
  own email, chat, and webhook choices are not applied to that event. \
  Enforced in: `services/notifications/app/services/preferences_client.py` (`PreferencesClient`, `read_stored_preferences`) \
  Pinned by: `services/notifications/tests/test_preferences_client.py` (`test_fetch_falls_back_on_http_error`, `test_fetch_falls_back_on_non_200`, `test_get_returns_stored_prefs`); `services/notifications/tests/test_peer_answers_that_cannot_be_used.py` (`test_the_consumer_reads_the_defaults_once_and_asks_again`, `test_an_event_is_delivered_in_app_and_acked_on_such_preferences`)
- **INTEG-PREFS-8.** Consumer-side preferences are cached per user for
  `PREFERENCES_CACHE_TTL_SECONDS`, and concurrent misses make one fetch. \
  Enforced in: `services/notifications/app/services/preferences_client.py` (`PreferencesClient`); `services/common/herd_common/ttl_cache.py` (`TTLCache`) \
  Pinned by: `services/notifications/tests/test_preferences_client.py` (`test_cache_hit_avoids_second_http_call`, `test_cache_expires_after_ttl_forces_refetch`, `test_concurrent_callers_fetch_once`)
- **INTEG-PREFS-9.** An event the user turned off is sent on no channel, and a channel
  the user turned off is skipped for every event. \
  Enforced in: `services/notifications/app/services/nats_consumer.py` (`_dispatch`) \
  Pinned by: `services/notifications/tests/test_nats_consumer.py` (`test_handle_event_respects_event_opt_out`, `test_handle_event_respects_channel_opt_out`); `services/notifications/tests/test_multichannel_dispatch.py` (`test_only_enabled_channels_receive`); `tests/integration/test_notifications_flow.py` (`test_disabled_event_suppresses_notification`)
- **INTEG-PREFS-10.** A preferences update whose `events` names an event holding a NUL
  character answers 422 with one item of type `text_holds_nul` at `["body", "events",
  "<name>", "[key]"]` and the message `Value holds a NUL character, which no database
  column takes`, before user-profile is asked: the names are written as keys into
  user-profile's `extras`, a `jsonb` column that refuses a NUL (OPS-PREF-8), and before
  issue #1764 that write failed there with a 500 this route relayed as the 503
  `user-profile error: 500`. \
  Enforced in: `services/notifications/app/schemas/preferences.py` (`NotificationPreferencesUpdate`); `services/common/herd_common/column_text.py` (`ColumnText`) \
  Pinned by: `services/notifications/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_an_event_name_holding_a_nul_is_a_422_before_any_call`)
- **INTEG-PREFS-11.** An event type with no preference of its own follows another's:
  `reservation.wiring_unblocked` is sent exactly when `reservation.wiring_refused` is on
  (the Settings toggle `Wiring not set up`), so a user who muted the refusal never hears
  the all-clear either. Its own name is never read, even when stored, is not in
  `DEFAULT_EVENT_TYPES`, and gets no Settings toggle (issue #2135). \
  Enforced in: `services/notifications/app/schemas/preferences.py` (`PREFERENCE_KEY_OF`, `preference_key`, `NotificationPreferences`) \
  Pinned by: `services/notifications/tests/test_preferences.py` (`test_the_refusal_choice_decides_the_all_clear`, `test_a_stored_key_of_its_own_is_never_read`, `test_it_is_on_by_default_and_has_no_settings_key`, `test_every_other_event_keeps_its_own_key`); `services/notifications/tests/test_functional_dispatch_path.py` (`test_a_cleared_refusal_reaches_its_owner_once_under_the_refusal_choice`)

**Out of scope.** User-profile's own storage and merge of `extras`.

### 8.12 Outbound notification channels

**What it does.** A user who opts in can also receive notifications by email, in a
shared chat channel, or at an instance-level webhook; a broken channel never blocks the
others or the bell.

**Surfaces.** `default_dispatchers` and the dispatchers in
`services/notifications/app/services/dispatchers/`; `run_outbound` in
`services/notifications/app/services/dispatchers/outbound.py`; `ContactClient` in
`services/notifications/app/services/contact_client.py`.

**Rules.**

- **INTEG-OUT-1.** Channels are tried in the order in-app, email, chat, webhook. \
  Enforced in: `services/notifications/app/services/dispatchers/__init__.py` (`default_dispatchers`) \
  Pinned by: `services/notifications/tests/test_multichannel_dispatch.py` (`test_default_dispatchers_lists_all_channels_in_app_first`, `test_event_fans_out_to_all_enabled_channels`)
- **INTEG-OUT-2.** A channel whose transport is not configured is skipped with a log and
  no claim: email needs `SMTP_HOST` and `EMAIL_FROM`, chat needs `CHAT_WEBHOOK_URL`, and
  the webhook channel needs both `OUTBOUND_WEBHOOK_URL` and `WEBHOOK_SIGNING_SECRET`, so
  an unsigned webhook is never sent. \
  Enforced in: `services/notifications/app/services/dispatchers/email.py` (`_is_configured`); `services/notifications/app/services/dispatchers/chat.py` (`_is_configured`); `services/notifications/app/services/dispatchers/webhook.py` (`_is_configured`) \
  Pinned by: `services/notifications/tests/test_outbound_dispatchers.py` (`test_email_noop_when_not_configured`, `test_chat_noop_when_not_configured`, `test_webhook_noop_when_secret_missing`)
- **INTEG-OUT-3.** An outbound send first commits a claim unique on (channel, user, event
  key); a claim that already exists skips the send, and a send that fails releases the
  claim so a redelivery retries. A crash between the claim and the send's end suppresses
  that notification for good, so outbound delivery is at most once. By decision; see
  issue #83 and the docstring of `OutboundDelivery`. Only a unique violation (SQLSTATE
  23505, read through `herd_common.db_refusal.sqlstate_of`) is an existing claim: any
  other integrity refusal of the claim (a NOT NULL violation, for one) is rolled back
  and raised from `run_outbound`, with no send and no `notification_deduped` line
  (#1822). \
  Enforced in: `services/notifications/app/services/dispatchers/outbound.py` (`run_outbound`, `already_delivered`, `_release`); `services/notifications/app/models/outbound_delivery.py` (`OutboundDelivery`); `services/common/herd_common/db_refusal.py` (`sqlstate_of`, `UNIQUE_VIOLATION`) \
  Pinned by: `services/notifications/tests/test_outbound_dispatchers.py` (`test_email_redelivery_does_not_resend`, `test_webhook_redelivery_does_not_repost`, `test_email_send_failure_releases_ledger_for_retry`, `test_run_outbound_releases_reserved_slot_on_send_failure`, `test_only_a_unique_violation_is_an_earlier_claim`, `test_run_outbound_raises_a_claim_refusal_that_is_not_a_duplicate`)
- **INTEG-OUT-4.** A failed outbound send is logged `outbound_dispatch_failed` and
  swallowed: the other channels still run and the message is acked, so that channel is
  retried only by a redelivery. \
  Enforced in: `services/notifications/app/services/dispatchers/outbound.py` (`run_outbound`) \
  Pinned by: `services/notifications/tests/test_multichannel_dispatch.py` (`test_one_channel_failure_does_not_block_others`)
- **INTEG-OUT-5.** Only an answer from auth is cached, for
  `PREFERENCES_CACHE_TTL_SECONDS`: a contact, or `None` for a 404 (unknown or
  deactivated user). The `None` a missing token, a transport error, another non-200, or
  a malformed body answers (INTEG-OUT-6) is returned as `Uncached` and not stored, so the
  next event asks auth again. \
  Enforced in: `services/notifications/app/services/contact_client.py` (`ContactClient`); `services/common/herd_common/ttl_cache.py` (`TTLCache`, `Uncached`) \
  Pinned by: `services/notifications/tests/test_contact_client.py` (`test_failed_lookup_is_not_cached`, `test_not_found_is_an_answer_and_is_cached`, `test_missing_token_is_not_cached`)
- **INTEG-OUT-6.** The contact lookup (auth, internal token) answers `None` on a missing
  token, a transport error, a non-200, or a malformed body: one that is not a JSON
  object, is nested too deep, or has no string `email` and string `username` (a null or a
  number is no address; issue #2256). Email is then skipped,
  logged `email_no_recipient`, and chat names the user by id. \
  Enforced in: `services/notifications/app/services/contact_client.py` (`ContactClient`); `services/notifications/app/services/dispatchers/email.py` (`EmailDispatcher`); `services/notifications/app/services/dispatchers/chat.py` (`ChatDispatcher`) \
  Pinned by: `services/notifications/tests/test_contact_client.py` (`test_returns_none_on_transport_error`, `test_returns_none_on_404`, `test_no_token_returns_none`, `test_returns_none_on_malformed_json`); `services/notifications/tests/test_peer_answers_that_cannot_be_used.py` (`test_a_contact_that_cannot_be_used_is_none_and_asked_again`); `services/notifications/tests/test_email_dispatcher.py` (`test_send_skips_when_contact_is_none`, `test_send_skips_when_contact_has_no_email`)
- **INTEG-OUT-7.** Email is plain text to the user's address, with the title as subject,
  sent on a worker thread; STARTTLS when `SMTP_USE_TLS`, and a login only when
  `SMTP_USERNAME` is set. \
  Enforced in: `services/notifications/app/services/dispatchers/email.py` (`_send_smtp`, `EmailDispatcher`) \
  Pinned by: `services/notifications/tests/test_email_dispatcher.py` (`test_send_smtp_builds_message_and_sends_plain`, `test_send_smtp_starttls_and_login_when_configured`, `test_send_smtp_tls_without_credentials_skips_login`, `test_send_runs_send_smtp_in_thread_when_configured`)
- **INTEG-OUT-8.** The webhook channel POSTs compact JSON `{user_id, event_type, title,
  body, data, dedupe_key}` signed `X-HERD-Signature: sha256=<hex>` over the exact bytes
  with `WEBHOOK_SIGNING_SECRET`, through the shared `sign_body` and
  `WEBHOOK_SIGNATURE_HEADER` that integration's registered webhooks also use (#1079), so
  the two outbound paths sign identically. \
  Enforced in: `services/notifications/app/services/dispatchers/webhook.py` (`WebhookDispatcher`); `services/common/herd_common/webhooks.py` (`sign_body`, `WEBHOOK_SIGNATURE_HEADER`) \
  Pinned by: `services/notifications/tests/test_outbound_dispatchers.py` (`test_webhook_posts_signed_when_configured`, `test_sign_body_is_hmac_sha256_hex`, `test_webhook_channel_signs_through_the_shared_helper`, `test_webhook_channel_bytes_and_headers_unchanged_by_shared_signer`)
- **INTEG-OUT-9.** The chat channel POSTs `{"text": "[<username>] <title>: <body>"}` to
  the one configured chat URL. \
  Enforced in: `services/notifications/app/services/dispatchers/chat.py` (`ChatDispatcher`) \
  Pinned by: `services/notifications/tests/test_outbound_dispatchers.py` (`test_chat_posts_when_configured`)
- **INTEG-OUT-10.** A message with no event key is sent without a claim and never
  deduplicated. \
  Enforced in: `services/notifications/app/services/dispatchers/outbound.py` (`already_delivered`, `_release`) \
  Pinned by: `services/notifications/tests/test_outbound_dispatchers.py` (`test_null_dedupe_key_is_not_deduplicated`, `test_release_is_noop_for_null_dedupe_key`)

**Out of scope.** Per-user chat or webhook credentials, and replies from chat. By
decision; see `FEATURES.md` (Notifications and dispatch channels).

### 8.13 Notification bell and settings page

**What it does.** A signed-in user sees a bell with an unread badge in the header, opens
it to read, mark read, or delete recent notifications, and chooses channels and event
kinds on the Settings page.

**Surfaces.** `frontend/src/components/NotificationBell.tsx`,
`frontend/src/pages/SettingsPage.tsx`, `frontend/src/api/notifications.ts`.

**Rules.**

- **INTEG-UI-1.** The bell renders nothing for a signed-out visitor; for a signed-in user
  it polls the unread count every 30 seconds and shows it as a badge when above zero. The
  count goes through `loadState` (issue #1800): while the first read is out the bell shows
  no badge and no marker, and so does a first read that failed while its retry is pending
  (the app's client retries a failed read once); a read that fails before any succeeded
  is never shown as zero: the bell shows a neutral `?` marker (gray, where the badge sits,
  titled `Unread count unavailable`) and its accessible name is `Notifications, unread
  count unavailable` instead of `Notifications`, until a read succeeds; a read that fails
  after one succeeded keeps the last count, with no marker. The service answers a SQL
  count, so a usable `count` is a whole number of zero or more no greater than
  `Number.MAX_SAFE_INTEGER`; any other answer (an empty object, a text or null `count`, a
  negative or fractional `count`, one past that bound or one that parses to Infinity, a
  list, `null`) is a failed read (`fetchUnreadCount` rejects it), never zero. \
  Enforced in: `frontend/src/components/NotificationBell.tsx` (`NotificationBell`, `countState`, `countUnavailable`); `frontend/src/api/notifications.ts` (`useUnreadCount`, `fetchUnreadCount`); `frontend/src/lib/loadState.ts` (`loadState`); `frontend/src/queryClient.ts` (`queryClient`) \
  Pinned by: `frontend/src/test/components/NotificationBell.test.tsx` (`returns null when not authenticated`, `shows unread badge when count > 0`, `a count read that fails before any succeeded (%s), while the list read %s, shows the unavailable marker, never what zero shows`, `a count read that answers %i, while the list read %s, shows no marker, and Mark all read follows either read`, `while the first count read is out, the bell shows no marker and no badge, and Mark all read follows the list`, `with the app's own retry setting, the marker shows only once the retry of the first count read has also failed`, `a count read that fails (%s) after one succeeded keeps the last count and shows no marker`, `the marker goes once a count read succeeds, and the bell shows that count`); `frontend/src/test/api/notifications.test.tsx` (`useUnreadCount is disabled when not authenticated`, `fetchUnreadCount answers a count of %i as that count`, `fetchUnreadCount rejects %s as an answer without a usable count`); `tests/e2e/test_notifications_bell.py` (`test_notifications_bell_renders_for_admin`)
- **INTEG-UI-2.** Opening the panel refetches the 20 newest notifications and lists them,
  or shows `No notifications yet.` when the read succeeds with none; its Settings button
  goes to `/settings`. The list goes through `loadState` (issue #1781): while the first
  read is out the panel shows `Loading notifications...`; a read that fails before any
  succeeded shows `Could not load notifications.` with the reason and Retry (`LoadError`),
  never the empty text; a read that fails after rows were shown keeps them, under `Could
  not refresh notifications.` with the reason and Retry (`LoadErrorNotice`). An answer
  whose items hold a row that is not a JSON object (a null, a string, a number, a list)
  is not usable (issue #1800, `rowsAreObjects`, the `isValid` the list passes to
  `loadState` and `LoadErrorNotice`): it is a failed read, shown as `Could not load
  notifications.` with Retry, so neither the panel nor the check behind Mark all read
  reaches a row it cannot read, and the bell, which sits outside every route's error
  boundary, still renders with the panel closed. The badge follows the unread-count read
  alone (INTEG-UI-1); Mark all read follows either read (INTEG-UI-4), so with the list
  read failed and the count read failed before any succeeded, the bell shows the
  unavailable marker and Mark all read stays disabled. \
  Enforced in: `frontend/src/components/NotificationBell.tsx` (`NotificationBell`, `listState`, `rowsAreObjects`); `frontend/src/lib/loadState.ts` (`loadState`, `noItems`, `isPlainObject`); `frontend/src/components/ui/LoadError.tsx` (`LoadError`, `LoadErrorNotice`) \
  Pinned by: `frontend/src/test/components/NotificationBell.test.tsx` (`a list answer holding a row that is %s, while the count read %s, is a failed list read: the bell renders with the panel closed, the panel shows the load error, and a later good answer recovers`, `opens the panel and lists notifications`, `shows empty state when there are no notifications`, `a list read that fails on open (%s, the count read %s) shows the load error with Retry, never the empty text`, `Retry after a failed list read lists the stored notifications`, `an empty list read on open still says No notifications yet., with no load error`, `shows Loading notifications... while the first list read is out, not the empty text`, `%s that fails, followed by a list read that fails, shows both the action's failure and that the list could not be refreshed`); `tests/e2e/test_notifications_bell.py` (`test_notifications_bell_opens_panel`, `test_notifications_settings_link_navigates`)
- **INTEG-UI-3.** Each listed notification is a list item holding two sibling buttons,
  never one inside the other: the notification itself and its `Delete notification`
  control, each a separate keyboard stop with its own accessible name; the list query
  runs only while signed in, the same gate as the unread count. \
  Enforced in: `frontend/src/components/NotificationBell.tsx` (`NotificationBell`, `handleDelete`); `frontend/src/api/notifications.ts` (`useNotifications`) \
  Pinned by: `frontend/src/test/components/NotificationBell.test.tsx` (`makes no list request while signed out`, `Delete removes that notification through the API and does not mark it read`, `the item and its Delete are separate keyboard stops with their own names`, `never nests a button inside a button`)
- **INTEG-UI-4.** Clicking an unread notification marks it read; Mark all read is
  enabled when either read shows something unread, a count above zero (the last count
  that succeeded) or at least one unread row anywhere in the list the panel shows, and
  disabled otherwise (issue #1800), as well as while its own request is out
  (INTEG-UI-10): a count read that failed before any succeeded shows nothing unread, and
  neither does a list read that shows no rows (still out, failed, or of a shape the panel
  cannot read, a row that is not a JSON object included). \
  Enforced in: `frontend/src/components/NotificationBell.tsx` (`handleItemClick`, `listShowsUnread`, `somethingUnread`, `rowsAreObjects`) \
  Pinned by: `frontend/src/test/components/NotificationBell.test.tsx` (`clicking an unread notification marks it read through the API`, `clicking a read notification sends nothing`, `Mark all read is disabled while nothing is unread`, `Mark all read is enabled while something is unread`, `a count read that fails before any succeeded (%s), while the list read %s, shows the unavailable marker, never what zero shows`, `a count read that answers %i, while the list read %s, shows no marker, and Mark all read follows either read`, `a list answer holding a row that is %s, while the count read %s, is a failed list read: the bell renders with the panel closed, the panel shows the load error, and a later good answer recovers`); `tests/e2e/test_flows_effects_playwright.py` (`test_notification_round_trip`)
- **INTEG-UI-5.** The Settings page shows the in-app toggle, the three outbound toggles
  (off unless stored on), and one toggle per event kind for the eight kinds that have a
  preference of their own (`Reservation failed` since #1077, `Wiring not set up` for
  `reservation.wiring_refused`, which also governs `reservation.wiring_unblocked`,
  INTEG-PREFS-11), each on unless stored off. Save sends the switches the user changed on
  the page since it last showed them as stored, and no others (issue #2385): a switch set
  and set back is no change, and a change is over once an answer shows it as stored, whoever
  stored it, so it does not come back when another tab then stores the other value. An
  answer the page cannot use ends no change; leaving the page drops them all. While the
  save is out the switches and Save are disabled, unless the page is left and opened again.
  A save that succeeds toasts `Preferences saved`, and the page shows what is stored then,
  what another tab stored included, with no change left to save. A save with no answer
  15 s after the click (`SETTINGS_SAVE_LIMIT_MS`) is given up, also when it waits on a token
  refresh, and one made while the browser is offline fails at once; the page sends neither
  again by itself. A save refused with a 4xx toasts the server's reason, or `Failed to
  save preferences` when it gives none; any other failure, a 503 included (INTEG-PREFS-3),
  may follow a save that was stored, and toasts `No usable answer came back, so your
  changes may or may not have been saved. Check your choices in Settings, then save
  again.` in a toast that stays until it is dismissed, Save is pressed again, or the page
  is left; a save that fails after the page was left shows it on the page open then,
  Settings opened again included. After any failure the changes stay for the next Save and
  the page reads the preferences again, which ends those the answer shows as stored. Until
  the page reads it as stored, a save that was stored and lost its answer looks to the
  page like one that was never stored. When another tab undoes it in that time, the next
  Save sends its change again (#2372 is the same limit of the list settings). When the
  user sets the switch back in that time, that is no change: Save does not send it, and
  the page's next answer shows the switch as it is stored.
  A tab opened before the upgrade sends every switch until it is reloaded. When the
  preferences read fails, the Notifications section shows `Could not load your notification preferences.` with the server's reason
  and Retry, and no toggles and no Save, so a save never replaces the stored choices with
  the defaults; a failed profile read shows `Could not load your profile.` with Retry
  instead of `Loading profile...` (issue #1320). Preferences answered with the web app's
  HTML page or with JSON that is not an object count as a failed read. When a refresh of
  preferences already shown fails, the toggles stay and `Could not refresh your
  notification preferences.` with Retry shows above them. \
  Enforced in: `frontend/src/pages/SettingsPage.tsx` (`SettingsPage`, `EVENT_LABELS`, `OUTBOUND_CHANNELS`, `useSaveSwitches`, `toastSaveFailure`, `takeDownSaveFailure`); `frontend/src/hooks/useUnsavedSwitches.ts` (`useUnsavedSwitches`); `frontend/src/lib/notificationChanges.ts` (`UnsavedSwitches`, `afterClick`, `afterRead`); `frontend/src/api/notifications.ts` (`updateNotificationPreferences`, `useUpdateNotificationPreferences`); `frontend/src/lib/removalOutcome.ts` (`toastWriteFailure`, `REFUSES_WITH_4XX_ONLY`) \
  Pinned by: `frontend/src/test/pages/SettingsPage.test.tsx` (`shows a loading state then renders all event toggles`, `shows the failed event on by default and sends an opt-out explicitly`, `shows the wiring refusal event on by default and sends an opt-out explicitly`, `renders outbound channel toggles defaulting off`, `toggling and saving sends the new payload to the API`, `toasts an error when the save call fails`, `keeps, and then shows, what another tab stored, and never sends a saved change again`, `keeps a change whose save failed, and sends the same change when tried again`, `reads the settings again after a failed save, which may have been stored`, `a failed save says so and frees the switches while the read after it is still out`, `does not send a choice that another tab stored as well`, `a change read back as stored is over: %s, then turned it off`, `keeps a change over reads that show the other value, whatever else they bring`, `keeps a change over an answer the page cannot use`, `drops the unsaved changes when the page is left`, `shows what a save answers, when that is not what it sent, and has nothing left to save`, `does not send a switch set and set back, whatever another tab stores after`, `holds every switch while a save is out`, `a save that is %s says what is known, and keeps its change`, `gives up a save with no answer after the bound, and follows what is stored from then on`, `gives up a save that waits on a token refresh at the same bound`, `a save made offline fails at once and is never sent later`, `a read answered before the save does not replace what the save stored`); `frontend/src/test/pages/SettingsPage.saveFailureToast.test.tsx` (`stays, once, until its Dismiss button closes it`, `goes when Save is pressed again, and a second failure is a new message, not the old one`, `does not stand beside the next save's outcome: %s`, `goes when the page is left`, `of a save that fails after the page was left shows there, and is true back in Settings`); `frontend/src/test/lib/notificationChanges.test.ts` (`with %s, only the other value is a change`, `a change to %s outlives a read of the other value, not one of its own`, `a read ends the changes it shows as stored and keeps the others, in both groups`, `an answer the page cannot use (%j) shows nothing as stored`); `tests/e2e/test_two_tabs_notification_settings_playwright.py` (`test_two_tabs_that_change_different_switches_keep_both`, `test_a_change_the_page_showed_as_stored_is_not_sent_when_another_tab_undoes_it`); `tests/e2e/test_settings_page.py` (`test_settings_event_toggle_round_trip`, `test_settings_email_channel_round_trip`, `test_settings_shows_failed_event_toggle_checked_by_default`); `frontend/src/test/pages/pageLoadFailureForms.test.tsx` (`Retry loads the stored preferences, not the defaults`, `a failed profile load shows its load error instead of loading forever`, `SettingsPage: preferences answered with HTML show the alert and no form or Save`, `SettingsPage: preferences answered with a JSON list show the alert and no form`, `keeps the record on screen and says the refresh failed, with Retry`)
- **INTEG-UI-10.** A bell action (Delete, marking a notification read by clicking it, Mark
  all read) that the server refuses or that gets no usable answer says so in the open
  panel, in a `role="alert"` line under its header, and the list and the unread count are
  read again whatever the outcome, so the bell shows what is stored; the line does not
  wait for those reads, and when the list read fails, the rows already shown stay under
  `Could not refresh notifications.` (INTEG-UI-2) beside it. A refusal (a 4xx
  that reaches the bell, or a 503) shows the server's text through `errorDetail`, else
  `Failed to delete notification`, `Failed to mark the notification read`, or `Failed to
  mark all notifications read`; any other failure (no answer, an unreadable one, a 500, a
  gateway 502, 503, or 504) says `No usable answer came back, so the notification may have been
  deleted. Check the list before trying again.`, the same with `may have been marked
  read.`, or `No usable answer came back, so the notifications may have been marked read.
  Check the list before trying again.` (`writeFailureText`, the text
  `toastWriteFailure` shows on the list pages: each route answers its 4xx before any
  change, and none answers a 503 of its own). An action clears the line when it
  starts and sets it when it fails, so the line shows the newest failure, an earlier
  action's included when it fails after a later one started; an action the server takes
  shows none. Closing the panel (the bell button, a click outside, Settings) clears it; a
  failure that lands while the panel is closed shows when it opens again. A row's Delete
  ignores a repeat click and reads as disabled (`aria-disabled`) from the moment it is
  sent: after a delete the server took it stays so until its row leaves the list, so a
  second click never draws the 404 of a notification already gone, and after a
  failed one it can be clicked again; the other rows' Deletes stay usable. Mark all read is
  disabled while its request is out. A repeated mark read can be sent twice and is harmless:
  the service answers a mark read of a notification already read with 200 (issue #1781). \
  Enforced in: `frontend/src/components/NotificationBell.tsx` (`runAction`, `handleItemClick`, `handleDelete`, `deletingRef`, `deletingIds`, `handleMarkAllRead`, `togglePanel`, `DELETE_ANSWER_LOST_TEXT`, `MARK_READ_ANSWER_LOST_TEXT`, `MARK_ALL_READ_ANSWER_LOST_TEXT`); `frontend/src/api/notifications.ts` (`useMarkNotificationRead`, `useMarkAllNotificationsRead`, `useDeleteNotification`); `frontend/src/lib/removalOutcome.ts` (`writeFailureText`) \
  Pinned by: `frontend/src/test/components/NotificationBell.test.tsx` (`%s refused with %s says so in the open bell, reads the list and the count again, and keeps what is stored`, `%s with no usable answer (%s) says it may have happened and shows what is stored after it`, `%s the server takes shows no error and reads the list and the count again`, `the next action clears the shown failure, and its own failure replaces it`, `closing the bell clears the failure, and one that lands while it is closed shows when it opens`, `an earlier action's failure is shown even when a later action started before it failed`, `%s that fails shows its failure while the list read after it is still out`, `%s that fails, followed by a list read that fails, shows both the action's failure and that the list could not be refreshed`, `a double click on one Delete sends one delete, shows no error, and leaves the other rows usable`, `a second click on a Delete the server took, while its row is still drawn, sends nothing and shows no 404`, `a Delete that failed can be clicked again, and the retry is sent`, `a double click on an unread notification is safe: marking a read one again answers 200`, `a double click on Mark all read sends one request: the button is disabled while it is out`)

**Out of scope.** The header layout around the bell (`frontend/src/components/layout/AppLayout.tsx`).

### 8.14 Webhooks page

**What it does.** An admin registers, lists, pauses, resumes, and deletes webhook
subscriptions and reads each one's delivery ledger from Administration, Webhooks
(`/admin/webhooks`, issue #1330), over the routes of section 8.3 with no backend change;
the signing key is shown once, at registration.

**Surfaces.** `frontend/src/pages/admin/WebhooksPage.tsx`,
`frontend/src/components/admin/RegisterWebhookDialog.tsx`,
`frontend/src/components/admin/WebhookDeliveriesDialog.tsx`,
`frontend/src/components/admin/WebhookName.tsx`,
`frontend/src/components/admin/OneTimeSecretPanel.tsx`,
`frontend/src/components/admin/OneTimeSecretLeaveGuard.tsx`, `frontend/src/api/webhooks.ts`,
`frontend/src/api/oneTimeSecret.ts`, `frontend/src/lib/webhooks.ts`,
`frontend/src/types/webhook.types.ts`.

**Rules.**

- **INTEG-UI-6.** The Webhooks page sits in the AdminGuard route group, so only an admin
  or superadmin reaches it (any other viewer is sent to `/topology`), and it has no role
  check of its own: both roles may do everything on it, as every subscription route
  allows them (INTEG-HOOK-1). It lists every subscription the list route answers, in its
  order, with the target URL, the description, the event names, Active or Paused (from
  `is_active`), and the creation date. A subscription whose delete did not finish
  (`delete_pending`, INTEG-HOOK-25) shows `Delete unfinished` instead, with `It receives
  no events. Delete it again to finish.` beside it, and offers Deliveries and Delete but
  neither Pause nor Resume. A target URL is rendered as text, never as a link
  (in the list, in the summary beside a new key, in the deliveries dialog, and in the
  confirm dialogs and the toast that name a subscription by it), and the page never
  requests it. Each row's actions are named for the subscription: its description when
  that holds more than spaces, else its target URL (`Show deliveries of webhook <name>`,
  `Pause webhook <name>`, `Resume webhook <name>`, `Delete webhook <name>`); each such
  label is plain text that ends with the name. Where a sentence or a title names a
  subscription (the two confirm dialogs, the deliveries dialog's title), the whole name
  is in a `<bdi>` (`WebhookName`) whose `[overflow-wrap:anywhere]` breaks a long unbroken
  name inside its box; the `<bdi>` holds the name as `containedText` gives it (CONVENTIONS,
  Toasts: a U+2069 that closes nothing in it dropped, an isolate it leaves open closed, a
  separator made a space), so no character of the name (a right-to-left override, a stray
  U+2069, a paragraph separator) reorders text outside it, and nothing is cut; the
  late-answer toast of INTEG-UI-8, whose text is a string, holds the name as `isolated`
  gives it (`containedText` of it between U+2068 and U+2069) and breaks anywhere. An
  active row offers Pause, which asks in a confirm dialog before it
  sends `{"is_active": false}`; a paused row offers Resume, which sends
  `{"is_active": true}` without asking. While a row's pause or resume is out, that row's
  Pause and Resume are disabled, so a second click sends nothing. Delete asks in a
  confirm dialog before it sends the delete. While the pause or delete a confirm dialog
  sent is out, its Pause or Delete and its Cancel are disabled and the dialog refuses
  Escape and every other close request (`ConfirmDialog` waits for the promise its
  handler returns), so a double click, or a second Enter or Space, sends one request and
  the dialog never reads as cancelled while the request is carried out; it closes once
  the answer is in. A refusal (the 409 of INTEG-HOOK-25 or
  INTEG-HOOK-26, a 503) is shown through `errorDetail` in a toast, the confirm dialog
  closes, and the row stays; after a refused delete the refetched list shows it as
  `Delete unfinished`. A 404 (another admin deleted the subscription
  after the page listed it) is shown the same way and refetches the list, so the stale
  row goes; a pause or resume refused with any other status does not refetch it. A
  delete refetches the list whatever the outcome, and a delete with no usable answer
  (no answer, an unreadable one, a 500, a gateway 502, 503, or 504) says, in a toast that
  stays until dismissed, that the webhook may have been deleted (`toastWriteFailure`:
  the route answers its 4xx and its 503 with the subscription kept). The page offers no
  change of URL, events, or description and no key rotation, since no route does
  (section 8.3, Out of scope). After a pause, resume, or delete the server took, the
  list is read again, and every row's Pause, Resume, and Delete are held
  (`aria-disabled`, their click ignored, focus kept) from that success until the list
  read after it (the one it started, or the next one when the page was left before the
  answer) has landed or failed, whenever the rows shown were stored before that success,
  the page left and opened again meanwhile included, so none is sent again from the old
  list; before a success, and after that read, no read of the list holds them
  (`useReadAfterAction`, issue #1799). \
  Enforced in: `frontend/src/routes.tsx` (`WebhooksPage`); `frontend/src/types/webhook.types.ts` (`Webhook`); `frontend/src/components/ui/StatusBadge.tsx` (`WEBHOOK_DELETE_PENDING`); `frontend/src/lib/adminNav.ts` (`ADMIN_NAV`); `frontend/src/lib/webhooks.ts` (`webhookName`); `frontend/src/lib/operatorText.ts` (`isolated`, `containedText`, `BREAK_ANYWHERE_CLASS`); `frontend/src/components/admin/WebhookName.tsx` (`WebhookName`); `frontend/src/pages/admin/WebhooksPage.tsx` (`WebhooksPage`, `changeActive`, `handlePause`, `handleDelete`); `frontend/src/components/ui/ConfirmDialog.tsx` (`ConfirmDialog`); `frontend/src/api/webhooks.ts` (`useSetWebhookActive`, `useDeleteWebhook`, `refetchListOnNotFound`); `frontend/src/lib/removalOutcome.ts` (`toastWriteFailure`); `frontend/src/pages/admin/WebhooksPage.tsx` (`listRead`) \
  Pinned by: `frontend/src/test/routes.test.tsx` (`the set of AdminGuard-guarded paths equals the expected list exactly`); `frontend/src/test/pages/WebhooksPage.test.tsx` (`renders one row per webhook in the route's order, its state, and actions named for it`, `renders a target URL as text, never as a link, and never requests it`, `Pause asks first, and Cancel sends nothing`, `Pause sends is_active false, toasts, and the row turns Paused with Resume`, `Resume sends is_active true without asking, toasts, and the row turns Active`, `a resume refused for a webhook with no signing key shows the server's text and stays Paused`, `Delete asks first, and Cancel sends nothing`, `Delete deletes that webhook, toasts, and the row is gone`, `a delete refused with %s shows the server's text, closes the confirmation, and keeps the row`, `a pause refused by the server shows its text, closes the confirmation, and keeps the row Active`, `a %s answered 404 shows the server's text and refetches the list, so the stale row goes`, `a refusal other than 404 does not refetch the list`, `while a resume is out the row's Resume waits, so a double click sends one request`, `a double click on %s's confirm sends one request; both buttons wait for the answer`, `the target URL is never a link in the key summary, the deliveries dialog, the confirm dialogs, or a toast`, `the late-answer toast that names a webhook by its URL holds it as text, never a link`, `the confirmations and the deliveries title isolate the name in a <bdi> that breaks anywhere, and cut nothing`, `a name holding a stray U+2069, an open isolate, or a separator is contained in every <bdi> that shows it`, `each row action's label is plain text that ends with the name, so nothing of it follows the name`, `the late-answer toast isolates the name between U+2068 and U+2069 and breaks it anywhere`, `a delete with no usable answer (%s) says it may have happened, until dismissed, and refetches the list`, `a refused delete refetches the list too`, `a webhook whose delete did not finish (is_active %s) shows Delete unfinished and what to do, and offers only Delete`, `a delete refused with 503 leaves the row Delete unfinished in the refetched list, and Delete again removes it`); `frontend/src/test/components/ConfirmDialog.test.tsx` (`a double click calls onConfirm once, and both buttons wait for the answer`, `two activations in one task, before the next render, call onConfirm once`, `pressing %s twice on Confirm calls onConfirm once`, `is enabled again after a rejection, which stays the owner's: one left unhandled is still reported`, `Cancel, Escape, and the cancel event do not reach onCancel while it is out, and do once it settled`, `a Confirm that disables itself gives focus to the dialog, where Escape is still the dialog's to answer`, `an owner that closes the dialog before its promise settles finds it enabled when it opens again`, `a handler that returns nothing is unchanged: every click calls it and nothing waits`); `frontend/src/test/api/webhooks.test.tsx` (`setting active to %s sends exactly {is_active} and refetches the list`); `tests/e2e/test_webhooks_playwright.py` (`test_webhook_register_shows_key_once_then_pause_resume_deliveries_delete`); `frontend/src/test/removal/removalPages.test.tsx` (`after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`); `frontend/src/test/pages/WebhooksPage.test.tsx` (`after a resume the server took, the row's actions wait for the list read it starts (issue #1799)`); `frontend/src/test/hooks/useReadAfterAction.test.tsx` (`an unmount and remount while the read is out still holds the old rows, until the read lands`, `the page left while the action was out (no query active at the success): the old rows are held when shown again, until the next read lands`, `a key change before the read lands holds the new key until its data is newer; after the read lands a key change holds nothing`, `the read after a success fails: nothing is held, and a later read that lands replaces the rows, holding nothing`, `before any success, a read (a refetch, another component's invalidation) holds nothing`); `frontend/src/test/pages/WebhooksPage.test.tsx` (`after a pause the server took, the row's Pause waits for the list read it starts: its click opens no confirmation (issue #1799)`); `frontend/src/test/lib/operatorText.test.ts` (`wraps text between U+2068 and U+2069, and leaves a plain or right-to-left name as it is`, `the two reported shapes stay inside: db, U+2069, U+202E, -root; and U+05D0, U+2067, x`, `treats an unmatched opener, an extra closer, a nested pair, and a separator together, each by its own rule`, `holds the invariant for every one, ordered pair, and ordered triple of the class, between ordinary and right-to-left letters`)
- **INTEG-UI-7.** The register form refuses exactly what `WebhookCreate` refuses, never
  more (INTEG-HOOK-2, INTEG-HOOK-3): an empty target URL, one over 2048 characters, or
  one that does not start with `http://` or `https://` (case-sensitive); no event; and a
  description over 1024 characters, each length counted in code points as the schema
  counts it, not in UTF-16 units. It offers the seven event names of
  `KNOWN_EVENT_TYPES` as checkboxes, sends the ticked ones in that order, sends the URL
  and the description as typed, leaves `description` out when it is empty, and never
  sends a `secret`, so the server generates the key (INTEG-HOOK-5). A refusal is a
  toast before any request. Whether the host resolves to a public address is decided
  by the server only; its refusal, and any other (422, 403, 413, 503), is shown through
  `errorDetail` in a toast and the form stays as typed.
  `frontend/src/test/fixtures/webhookFormCases.json` holds forms, the body sent for
  each, and whether the schema accepts it; the frontend test holds the form to it and
  the integration test holds the schema to it. Two cases are known disagreements, the
  only ones the table allows: a URL holding a NUL character and a URL holding a lone
  surrogate pass the form and are sent, and the server refuses each body with a 422
  (`text_holds_nul` at `body.target_url`, INTEG-HOOK-29; `string_unicode` at `body`);
  the table carries each answer, the integration test holds the running app to it, and
  the page shows its message, so the form is never stricter than the server. \
  Enforced in: `frontend/src/lib/webhooks.ts` (`WEBHOOK_EVENT_TYPES`, `webhookFormProblem`, `webhookCreateBody`, `codePointLength`); `frontend/src/components/admin/RegisterWebhookDialog.tsx` (`RegisterWebhookFlow`) \
  Pinned by: `frontend/src/test/lib/webhooks.test.ts` (`offers exactly the server's event names`, `%s: refused by the form exactly when the server refuses it`, `%s: sends the body the server judged`, `counts length in code points, as Python does, not UTF-16 units`, `the only cases the form sends and the server refuses are a NUL and a lone surrogate`); `services/integration/tests/test_webhook_form_parity.py` (`test_the_form_offers_exactly_the_known_event_types`, `test_the_cases_cover_both_outcomes_on_every_field`, `test_the_server_schema_accepts_the_sent_body_exactly_when_the_table_says`, `test_the_only_known_disagreements_are_a_nul_and_a_lone_surrogate`, `test_the_running_app_answers_a_known_disagreement_as_the_table_says`); `frontend/src/test/pages/WebhooksPage.test.tsx` (`offers the seven event names, none ticked, and sends no description when it is empty`, `%s is refused in a toast, with no request`, `a URL of 2048 code points in 4086 UTF-16 units is sent, since the server counts code points`, `%s shows the server's text and keeps the form`, `%s is sent, and the server's refusal reaches the admin`)
- **INTEG-UI-8.** The page shows the signing key from the register answer once, in the
  register dialog, read-only (`autocomplete` off), with a copy action, a note that it
  will not be shown again, and how a receiver checks `X-HERD-Signature`. It is held only
  in the state of the dialog's inner flow, which unmounts when the dialog closes (Done,
  the close button, or Escape), so closing drops it; the dialog does not close while
  the register request is in flight, and its Register button is disabled then. That
  holds whatever the browser does natively: focus stays in the dialog when its Register
  button disables itself, so Escape pressed any number of times reaches the shared
  `Modal` as a close request the dialog refuses, and a close the browser makes by itself
  is undone by `Modal`, which shows the dialog again while its owner keeps it open. The
  summary beside the key shows the target URL, the events, and the description, or
  `None` when there is none. While the request is in flight or the key is shown, the
  page asks before an in-app navigation leaves it and the browser asks before a reload
  or a tab close. The list is refetched after every register request, whatever its
  outcome. A 4xx, or a 503 integration wrote, registered nothing
  (its route refuses with a 4xx before it stores anything, and its 503 means the
  key could not be stored and nothing was): its text is shown through `errorDetail` in a toast. Any other failure
  may have registered the webhook (`REFUSES_WITH_4XX_OR_503`): no answer at all (a network
  error, a timeout), an answer the client cannot read, a 500 (the route can fail after
  its commit), a 503 with no `detail` (the gateway's), any other 5xx, any other status that reaches the page as a
  failure (a 1xx or a 3xx, which the route never answers), and a 2xx whose body has no
  non-empty string `secret` or a field the dialog renders of another type
  (`isUsableWebhookCreated`; such a body is never rendered). The toast then says no
  usable answer came back, so the webhook may have been registered without its key
  being shown, to check the list before registering it again and to delete it if it is
  there; it stays until the admin closes it with its Dismiss button
  (`toastErrorUntilDismissed`), as does the late-answer toast below. Either way the form
  stays as typed, so registering again is the admin's choice, made with the refetched
  list on the page. An answer that lands after the flow unmounted (Leave) is never shown
  and never toasted as a success: an error toast names the webhook as registered but its
  key not shown, to delete it and register it again (one that lands after a sign-out is
  dropped, IAM-UI-2 in `identity-and-access.md`, and the list shows the webhook).
  Register is not a TanStack mutation, so the key never enters the query or mutation
  cache, and the page puts it in no store, web storage, history state, router state,
  `window.name`, attribute of the document, cookie, URL, toast, or console line. \
  Enforced in: `frontend/src/api/webhooks.ts` (`useRegisterWebhook`, `isUsableWebhookCreated`); `frontend/src/api/oneTimeSecret.ts` (`useOneTimeSecretRequest`); `frontend/src/lib/removalOutcome.ts` (`REFUSES_WITH_4XX_OR_503`, `UnusableAnswerError`, `toastWriteFailure`); `frontend/src/components/admin/RegisterWebhookDialog.tsx` (`RegisterWebhookDialog`, `RegisterWebhookFlow`); `frontend/src/lib/toastUntilDismissed.ts` (`toastErrorUntilDismissed`); `frontend/src/components/ui/DismissibleToastText.tsx` (`DismissibleToastText`); `frontend/src/components/admin/OneTimeSecretLeaveGuard.tsx` (`OneTimeSecretLeaveGuard`); `frontend/src/components/admin/OneTimeSecretPanel.tsx` (`OneTimeSecretPanel`); `frontend/src/components/ui/Modal.tsx` (`Modal`); `frontend/src/hooks/useModalDialog.ts` (`useModalDialog`) \
  Pinned by: `frontend/src/test/pages/WebhooksPage.test.tsx` (`shows the key once with copy and the warning, and holds it nowhere else, before or after close`, `a key holding characters that markup escapes is held nowhere else either`, `the summary beside the key says None for a webhook registered without a description`, `does not close while the register request is in flight, so its answer is still shown`, `stays open through repeated Escapes and a native close while the request is out, and shows its answer`, `after %s the page says it may have been registered, keeps the form, and the refetched list shows the row`, `the may-have-been-registered toast stays until dismissed, and its Dismiss button closes it`, `a retry after a lost answer is the admin's choice, and the row is on the page before they make it`, `%s shows the server's text and keeps the form`, `an answer that lands after the page unmounted is reported as registered but not shown, never as a success`, `the late-answer toast stays until dismissed, and its Dismiss button closes it`, `asks while the request is out and while the key is shown; Keep editing stays`, `Leave while the request is out goes, and the late answer is reported as registered but not shown`, `does not ask %s`); `frontend/src/test/lib/toastUntilDismissed.test.tsx` (`stays past the default error duration, in the polite status region, until its Dismiss button closes it`, `passes a class to the toast's box and returns the toast's id`); `frontend/src/test/api/webhooks.test.tsx` (`register keeps the signing key out of the query client entirely (INTEG-UI-8)`); `frontend/src/test/api/oneTimeSecret.test.ts` (`a %i is a refusal: nothing was created`, `a 503 a service wrote, with %s, is a refusal`, `a 503 with %s leaves the outcome unknown`, `a %i leaves the outcome unknown`, `a %i, neither a 4xx nor a 503, leaves the outcome unknown`, `%s leaves the outcome unknown`, `a webhook answer with %s is refused`); `tests/integration/test_webhooks_flow.py` (`test_the_webhooks_page_calls_answer_no_signing_key`); `tests/e2e/test_webhooks_playwright.py` (`test_webhook_register_shows_key_once_then_pause_resume_deliveries_delete`)
- **INTEG-UI-9.** The deliveries dialog of a subscription reads its newest 100 ledger
  rows (`limit=100`, the route's default) and shows them in the route's order with the
  event name and id, the status as stored (`delivered`, `dead`, `failed`), the attempt
  count, the last answer's status, `last_error` as text, and when the row was written and
  delivered, with a count per status above them. Beside a `last_error` of `signing key
  not found` (INTEG-HOOK-27), which does not recover on its own, the row says `Its signing
  key is gone: delete this webhook and register it again.` The route answers no total, so when 100
  rows come back the dialog says older ones, if any, are not listed. It shows `No
  deliveries yet` for an empty ledger, `LoadError` with Retry for a failed read (a 404
  `Webhook not found` included, which also refetches the list, so the stale row goes),
  and keeps the rows under `LoadErrorNotice` when a Refresh fails. The target URL in its
  sentence is text in a `<bdi>`, as `containedText` gives it (CONVENTIONS, Toasts), broken
  at any character (`break-all`). The list route
  says nothing about deliveries, so a failing receiver is seen here only. \
  Enforced in: `frontend/src/components/admin/WebhookDeliveriesDialog.tsx` (`WebhookDeliveriesDialog`, `SIGNING_KEY_NOT_FOUND_HINT`); `frontend/src/api/webhooks.ts` (`useWebhookDeliveries`, `DELIVERIES_LIMIT`, `refetchListOnNotFound`); `frontend/src/lib/webhooks.ts` (`deliveryCounts`); `frontend/src/lib/operatorText.ts` (`containedText`) \
  Pinned by: `frontend/src/test/pages/WebhooksPage.test.tsx` (`lists the ledger the route answers, newest first as served, with each failure's text`, `beside a delivery whose signing key is gone, the row says to delete the webhook and register it again`, `an empty ledger shows the empty state`, `a read answered 404 shows the server's reason and refetches the list, so the stale row goes`, `a failed read shows the server's reason with Retry, which loads the ledger`, `an answer of %i rows says older ones are not listed: %s`, `Refresh reads the ledger again; a failed refresh keeps the rows and says so`, `a name holding a stray U+2069, an open isolate, or a separator is contained in every <bdi> that shows it`); `frontend/src/test/api/webhooks.test.tsx` (`deliveries reads the newest rows with the route's default limit, and nothing without an id`); `tests/e2e/test_webhooks_playwright.py` (`test_webhook_register_shows_key_once_then_pause_resume_deliveries_delete`)

**Out of scope.** The routes and their rules (sections 8.3 and 8.4); the Settings
page's Webhook toggle, which is the unrelated notification channel (section 8.13).

## 9. Errors

| Status | Error key or detail | When | Rule |
|---|---|---|---|
| 401 | `Not authenticated` | no bearer header on any route of either service | INTEG-FACADE-1 |
| 401 | `Could not validate credentials` | bad, expired, or subject-less token | INTEG-FACADE-1 |
| 401 | `Invalid subject in token` | a notification route with a `sub` that is not a UUID | INTEG-INAPP-2 |
| 403 | `Admin or superadmin role required` | a webhook route without an admin role | INTEG-HOOK-1 |
| 404 | `Webhook not found` | unknown subscription on read, pause or resume, delete, or deliveries | INTEG-HOOK-6, INTEG-HOOK-7, INTEG-HOOK-9, INTEG-HOOK-10 |
| 409 | `This subscription has no signing key; delete it and register it again` | a webhook PATCH resuming a subscription with no signing key | INTEG-HOOK-26 |
| 409 | `A delete of this subscription has not finished, so its signing key may be gone; delete it again` | a webhook PATCH resuming a subscription whose delete began and did not finish | INTEG-HOOK-9, INTEG-HOOK-25 |
| 409 | `The signing key of this subscription is the credential of at least one hypervisor in inventory; point each such hypervisor at another secret or delete it, then delete the subscription again` | a webhook delete whose key the secrets service refused to remove with 409 `secret_in_use`; the subscription is kept with `delete_pending` true | INTEG-HOOK-25 |
| 422 | `target_url must resolve to a public address` | a webhook destination whose host is not public, not allowlisted, or does not resolve | INTEG-HOOK-2 |
| 503 | `Secrets service unavailable` | a webhook registration whose signing key the secrets service did not store, or a webhook delete whose key it did not confirm removed for any reason but a 409 `secret_in_use` (every 404 but its own `Secret not found` included); the subscription is kept with `delete_pending` true | INTEG-HOOK-24, INTEG-HOOK-25 |
| 404 | `Notification not found` | unknown or foreign notification on mark read or delete | INTEG-INAPP-6, INTEG-INAPP-9 |
| 422 | validation list, each item exactly `{type, loc, msg}` | a facade body that fails `V1ReservationRequest`; a facade reservation id that is not a UUID; a webhook body with a bad URL, unknown or empty event types, or an over-long field; a webhook PATCH body that is not exactly a boolean `is_active`; a facade list or notification list parameter out of range | INTEG-FACADE-4, INTEG-FACADE-6, INTEG-FACADE-15, INTEG-HOOK-2, INTEG-HOOK-3, INTEG-HOOK-9, INTEG-INAPP-3 |
| upstream status | upstream `detail` or JSON body, else `Upstream error` | reservations refused a facade call | INTEG-FACADE-12, INTEG-FACADE-13 |
| 503 | `Reservations service unavailable` | reservations unreachable or slower than 10 seconds, or a 2xx body the facade cannot use | INTEG-FACADE-14, INTEG-FACADE-16 |
| 503 | `user-profile unreachable` | user-profile unreachable on a preferences read or write | INTEG-PREFS-3 |
| 503 | `user-profile error: <status>` | user-profile answered 400 or above | INTEG-PREFS-3 |
| 503 | `user-profile answer could not be read` | user-profile answered a preferences read or write with a body that cannot be used | INTEG-PREFS-3 |

Event outcomes. Neither consumer answers a caller; the outcome is the acknowledgement and
the log action.

| Outcome | Log action | When | Rule |
|---|---|---|---|
| acked, dead-lettered | `nats_poison_message` | the body is not JSON, or is JSON but not an object | INTEG-CONSUME-6, INTEG-CONSUME-7, INTEG-NCONSUME-6, INTEG-NCONSUME-7 |
| nacked with delay | `nats_message_nak` | a handler error before the fifth delivery | INTEG-CONSUME-8, INTEG-NCONSUME-8 |
| acked, dead-lettered | `nats_dlq_exhausted` | a handler error at the fifth delivery | INTEG-CONSUME-8, INTEG-NCONSUME-8 |
| acked, dead-lettered on that delivery, other recipients delivered | `notification_refused_by_database`, then `nats_dlq_permanent` | the database refused a value of a notification row (SQLSTATE class 22) | INTEG-NCONSUME-13 |
| acked, ledger row `dead` | `webhook_delivery_dead` | every POST attempt to a receiver failed | INTEG-HOOK-14 |
| acked, ledger row `failed` | `webhook_destination_refused` | the destination was not allowed when the delivery was due | INTEG-HOOK-23 |
| acked, ledger row `failed` | `webhook_signing_key_missing` | the subscription's signing key is gone | INTEG-HOOK-27 |
| nacked with delay (dead-lettered at the fifth delivery), ledger row `failed` | `webhook_signing_key_unavailable`, then `nats_message_nak` | the subscription's signing key could not be read | INTEG-HOOK-27 |
| acked, nothing sent | `notification_deduped` | the user or channel already has this event | INTEG-INAPP-1, INTEG-OUT-3 |
| acked, channel skipped | `outbound_dispatch_failed` | an email, chat, or webhook-channel send failed | INTEG-OUT-4 |

## 10. Interactions with other services

| Direction | Peer | Call | Purpose | On failure |
|---|---|---|---|---|
| Out (integration) | reservations | `POST /`, `GET /`, `GET /{id}`, `DELETE /{id}`, `PUT /{id}/release`, `GET /{id}/wiring-status` (caller's JWT, `RESERVATIONS_TIMEOUT_SECONDS`, 10 s by default) | every facade route | Fail closed: 503 (INTEG-FACADE-14), an unusable 2xx body too (INTEG-FACADE-16); a refusal is relayed (INTEG-FACADE-12) |
| Out (integration) | external receiver | `POST <target_url>` (`WEBHOOK_DELIVERY_TIMEOUT_SECONDS` per attempt, redirects not followed) | deliver an event | Retried, then a `dead` row; never fails the message (INTEG-HOOK-14, INTEG-HOOK-19); a destination not allowed is a `failed` row with no POST (INTEG-HOOK-23) |
| Out (integration) | DNS | resolve the `target_url` host at registration and before each delivery | the destination rule | Fail closed: 422 at registration, a `failed` row at delivery (INTEG-HOOK-2, INTEG-HOOK-23) |
| Out (integration) | secrets | `POST /internal/secrets`, `DELETE /internal/secrets/{id}?managed_by=integration` (internal token, `SECRETS_TIMEOUT_SECONDS`, 10 s by default) | store and remove a webhook signing key, a secret this service manages | Fail closed: a registration stores no row; a delete keeps the row, marked `delete_pending` and left out of every event whose targets are loaded after the mark, until the removal is confirmed; 503, or 409 with fixed wording for a delete the secrets service refuses with 409 `secret_in_use`; only its 404 `Secret not found` counts as already removed (INTEG-HOOK-24, INTEG-HOOK-25) |
| Out (integration) | secrets | `GET /internal/secrets/{id}/value` (internal token, `SECRETS_TIMEOUT_SECONDS`, 10 s by default), not cached | read a signing key for one delivery | Fail closed: nothing sent; a key that is gone is a `failed` row, a key that cannot be read is a `failed` row and a NAK (INTEG-HOOK-27) |
| Out (notifications) | auth | `GET /internal/admins` (internal token, 5 s), cached | health recipients | Fail open: no admin recipients for that event, not cached (INTEG-HEALTH-4, INTEG-HEALTH-5) |
| Out (notifications) | reservations | `GET /internal/active-users?device_id` (internal token, 5 s) | health recipients | Fail open: no holder recipients (INTEG-HEALTH-6) |
| Out (notifications) | user-profile | `GET /preferences/internal?user_id` (internal token, 5 s), cached | a recipient's preferences | Fail open: defaults for that event, not cached (INTEG-PREFS-6, INTEG-PREFS-7) |
| Out (notifications) | user-profile | `GET /preferences`, `PATCH /preferences` (caller's JWT, `USER_PROFILE_TIMEOUT_SECONDS`, 10 s by default) | the preferences proxy | Fail closed: 503 (INTEG-PREFS-3) |
| Out (notifications) | reservations | `POST /internal/names` (internal token, 2 s in all) | the purpose in a text that names a reservation | Fail open: the short id alone, and no read for 30 s after one with no answer (INTEG-ROUTE-10) |
| Out (notifications) | auth | `GET /internal/users/{id}/contact` (internal token, 5 s), cached | email address, chat username | Fail open: email skipped, chat by id, not cached (INTEG-OUT-5, INTEG-OUT-6) |
| Out (notifications) | SMTP server, chat URL, outbound webhook URL | SMTP send, `POST` (the channel's timeout) | outbound channels | Logged and swallowed; claim released (INTEG-OUT-3, INTEG-OUT-4) |
| Out (both) | NATS | DLQ publish | dead letters | Logged; the message is still acked (INTEG-CONSUME-9, INTEG-NCONSUME-9) |

## 11. Configuration

[ENV_VARS.md](../ENV_VARS.md) has the full list.

| Setting | Default | Effect |
|---|---|---|
| `WEBHOOK_DELIVERY_TIMEOUT_SECONDS` (integration) | `10.0` | Limit for each POST attempt to a receiver |
| `WEBHOOK_DELIVERY_ATTEMPTS` (integration) | `4` | Attempts in all before a `dead` row |
| `WEBHOOK_TEST_SINK_ENABLED` (integration) | `false` | Registers the echo sink; only the development and test override sets it |
| `WEBHOOK_ALLOWED_HOSTS` (integration) | empty | Hostnames or CIDRs admitted as webhook destinations although not public (INTEG-HOOK-2); the development and test override sets `integration,reservations`; a malformed CIDR refuses to start |
| `NATS_ACK_WAIT_SECONDS` (both) | `30` | In-flight window of every durable here; the override pins integration's to `4` (INTEG-SINK-4); below 2 refuses to start |
| `NATS_NAK_BACKOFF_SECONDS` (both) | `1,5,15,60,120` | Delay before each redelivery of a nacked message |
| `RESERVATIONS_SERVICE_URL` (both) | `http://reservations:8000` | The facade's upstream; notifications' holder lookup |
| `SECRETS_SERVICE_URL` (integration) | `http://secrets:8000` | Where webhook signing keys are stored, read, and removed (INTEG-HOOK-24, INTEG-HOOK-25, INTEG-HOOK-27) |
| `RESERVATIONS_TIMEOUT_SECONDS` (integration) | `10` | Timeout of each phase of a facade forward to reservations; above zero and finite or the service refuses to start (INTEG-FACADE-14) |
| `SECRETS_TIMEOUT_SECONDS` (integration) | `10` | Timeout of each phase of a signing key store, read, or removal (INTEG-HOOK-27) |
| `USER_PROFILE_TIMEOUT_SECONDS` (notifications) | `10` | Timeout of each phase of the preferences proxy's calls (INTEG-PREFS-3); the internal preferences read keeps 5 seconds |
| `PREFERENCES_CACHE_TTL_SECONDS` (notifications) | `30` | Cache for preferences and contacts |
| `HEALTH_NOTIFY_ADMIN_CACHE_TTL_SECONDS` (notifications) | `60` | Cache for the admin list |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_USE_TLS`, `SMTP_TIMEOUT_SECONDS`, `EMAIL_FROM` (notifications) | empty, `587`, empty, empty, `true`, `10`, empty | Email transport (INTEG-OUT-2, INTEG-OUT-7) |
| `CHAT_WEBHOOK_URL`, `CHAT_TIMEOUT_SECONDS` (notifications) | empty, `10` | Chat transport |
| `OUTBOUND_WEBHOOK_URL`, `WEBHOOK_SIGNING_SECRET`, `WEBHOOK_TIMEOUT_SECONDS` (notifications) | empty, empty, `10` | Instance-level webhook channel |
| `INTERNAL_API_TOKEN` (notifications, integration) | empty | Token for every internal call notifications makes, and for integration's signing key reads (INTEG-HOOK-27) |

Fixed in code, not configurable: five deliveries before a dead letter; one message per
fetch with a 5 second wait; the facade's 10 second upstream timeout; webhook retry delays
of 0.5 seconds doubling to 5; 5 second internal lookups and 10 second preference proxy
calls in notifications; the 20-item bell list and its 30 second unread poll.

## 12. Test coverage map

| Level | Where | Notes |
|---|---|---|
| Unit | `services/integration/tests/` (`test_facade.py`, `test_webhooks.py`, `test_webhook_destinations.py`, `test_webhook_signing_keys.py`, `test_signing_key_migration.py`, `test_delete_started_at_migration.py`, `test_webhooks_router_direct.py`, `test_webhook_form_parity.py`, `test_nats_consumer.py`, `test_nats_consumer_lifecycle.py`, `test_nats_consumer_heartbeat.py`, `test_version.py`, `test_config_ack_wait.py`); `services/notifications/tests/` (every file); `services/common/tests/test_durable_consumer_runtime.py` (the shared consumer runtime); `tests/unit/test_consumer_heartbeat_wiring.py`; the frontend tests named in sections 8.13 and 8.14 (vitest with MSW) | In-memory SQLite, except `test_webhook_signing_keys.py`, which uses a file-backed SQLite database with a connection per session because its fan-out tests run two deliveries at once; upstreams and NATS stubbed; SQLite enforces the cascade of INTEG-HOOK-8 only in the one test that turns on `PRAGMA foreign_keys` |
| Functional (through the service API) | the httpx-against-the-app tests in `test_facade.py`, `test_webhooks.py`, `test_webhook_signing_keys.py`, and `services/notifications/tests/test_router.py`; `services/notifications/tests/test_preferences_through_user_profile.py` (this service and a real user-profile in a process of its own); `services/notifications/tests/test_functional_dispatch_path.py`; each service's `test_nats_connect_real_client.py` (the real NATS client against a closed port, then a listener on it, with `/health` asked through the app while the start is retried) | The facade's upstream is a stubbed transport; the secrets service is the in-memory `FakeSecretsService` of `services/integration/tests/conftest.py` |
| Integration (running stack) | `tests/integration/test_v1_facade.py`, `test_webhooks_flow.py`, `test_webhook_slow_receiver_live.py`, `test_notifications_flow.py`, `test_notification_channels_flow.py`, `test_notification_settings_two_sessions.py`, `test_reservation_failed_notification.py`, `test_health_alerting_flow.py`, `test_nats_consumer_configs_live.py`, `test_consumer_start_retry_live.py`; `tests/contract/test_openapi_schema.py` | The health tests publish the event straight to `HERD_HEALTH` with a fresh `event_id` rather than driving the poller. The slow-receiver test binds a peer consumer and flakes on a stack other sessions use. `test_webhooks_flow.py` (`test_the_webhooks_page_calls_answer_no_signing_key`) walks the Webhooks page's calls in its order |
| Stress and load | `tests/load/locustfile.py` (`NotificationUser`: unread count, list, preference reads and writes) | Nothing loads the facade, webhook fan-out, or the consumers |
| Browser end-to-end | `tests/e2e/test_notifications_bell.py`, `tests/e2e/test_settings_page.py`, `tests/e2e/test_two_tabs_notification_settings_playwright.py`, `tests/e2e/test_webhooks_playwright.py` | `tests/e2e/test_flows_effects_playwright.py` (`test_notification_round_trip`) clicks mark read; nothing clicks a notification's delete in a browser; the facade has no interface; the webhooks e2e drives no delivery, so its deliveries view is read empty or as the stack has it |

Not run for this document: nothing here was checked against a running stack. The unit,
functional, integration, contract, load, and browser suites were read, not run; only
`tests/unit/` was run. The facade's generated OpenAPI document was compared with
`docs/api/v1-openapi.json` by building the app in-process. The shared consumer runtime
(issue #1350) was written with its unit tests, both services' suites, and the real-client
tests run; `tests/integration/test_consumer_start_retry_live.py` runs in CI's
`integration` job, not on the host that wrote it. The Webhooks page (issue #1330, section 8.14) was written
with its vitest suites and the parity test run; its integration and browser tests were
read against their fixtures, not run.

## 13. Known limits and gaps

Two documents are incomplete against the code this specification describes, tracked in
#1080: [ROLES.md](../ROLES.md) lists none of this area's routes, and
[ARCHITECTURE.md](../ARCHITECTURE.md) omits the facade's wiring status route.

### Open defects

None at present.

### Limits by decision

- The facade list forwards only `skip` and `limit` (INTEG-FACADE-6). Recorded in issue
  #959 and the docstring of `test_list_does_not_pass_through_internal_filters`.
- The facade relays wiring status verbatim and does not expose the manual wiring retry
  (INTEG-FACADE-10, INTEG-FACADE-11). Recorded in the docstring of
  `get_reservation_wiring_status`.
- The contract version stays `1.0.0` and the product version is served only by
  `GET /version`, outside the OpenAPI document (INTEG-VERSION-1, INTEG-VERSION-2).
  Recorded in issue #846 and the comments in `services/integration/app/main.py`.
- Webhook delivery is at least once: a receiver can see an event twice after a crash
  mid-POST, and must dedupe on `event_id`. Recorded in
  [EXTERNAL_API.md](../EXTERNAL_API.md) (Delivery semantics).
- A delivery error never fails the message, so one receiver's failure is not retried by
  redelivery unless the event is republished (INTEG-HOOK-19). Recorded in the comment in
  `handle_event`.
- Outbound notification channels are at most once (INTEG-OUT-3). Recorded in issue #83
  and the docstring of `OutboundDelivery`.
- Notification lists page by `offset` with `limit` up to 200, and `total` ignores
  `unread_only` (INTEG-INAPP-3, INTEG-INAPP-4). Recorded in the CHANGELOG entry for issue
  #597.
- A health event whose recipients cannot be resolved is lost (INTEG-HEALTH-7). Recorded
  in the docstring of `services/notifications/app/services/health_recipients.py`.
- Signing keys stored before migration 0003 are not moved into the secrets service: the
  subscriptions are paused and must be registered again (INTEG-HOOK-26), because those
  keys are also in every backup and write-ahead log taken before the upgrade. The
  migration cannot remove them from those copies. Recorded in the migration's docstring.
- A webhook's signing key is a secret the integration service manages (OPS-SECRET-20):
  an admin sees it in the secrets service's list and metadata, but no admin route
  reveals, replaces, or deletes it (OPS-SECRET-21), and inventory refuses it as a
  hypervisor credential (INV-HYP-17); a caller with the internal token can read it
  (OPS-SECRET-9). A hypervisor pointed at a key before the key was marked managed (or in
  one of the other ways INTEG-HOOK-25 lists) keeps
  working, cannot have its endpoint or type changed until it is pointed at another
  secret (INV-HYP-6), and still blocks the webhook's delete with 409 (INTEG-HOOK-25)
  until an admin points it at another secret. Recorded in issue #1650 and the docstring of
  `services/integration/app/services/signing_keys.py`.
- The cleanup after a registration commit that raised or was cancelled (INTEG-HOOK-24)
  decides by reading the row again. When that read fails the key is kept and logged
  `webhook_signing_key_orphaned`, because deleting the key of a written row would turn
  every delivery to it into `signing key not found`; an operator checks for the named
  subscription and, when it does not exist, removes the key through the internal delete
  the log line names (INTEG-HOOK-24), the only route that removes a managed secret. When the connection was
  lost while the server was still completing the commit, the read can run before that
  commit is visible, find no row, and delete the key of a row that then exists; every
  delivery to that subscription is `signing key not found` until it is deleted and
  registered again. Recorded in the docstring of `_settle_unwritten_registration`.
- A webhook delete and the cleanup of a failed registration need the secrets service,
  and through its delete guard (OPS-SECRET-14) the inventory service, to be reachable
  (INTEG-HOOK-25). Recorded in the docstring of `delete_webhook`.
- The mark of an unfinished webhook delete does not survive a downgrade below migration
  0005 followed by an upgrade: the downgrade pauses the row and drops the column, so the
  row comes back paused and unmarked, and a resume of it is allowed although its key may
  be gone (INTEG-HOOK-25). The downgrade keeps `signing_key_id`, because clearing it
  would make a later delete skip a key that may still exist. Recorded in the docstring
  of migration 0005.
- Chat and the outbound webhook are instance-level destinations with no per-user
  credentials. Recorded in `FEATURES.md` (Notifications and dispatch channels).

### Rules with no test

- INTEG-HOOK-4: repeated event names stored once.
- INTEG-HOOK-22: the ledger key with neither an event id nor metadata.
- INTEG-INAPP-7: marking a read notification read again.
