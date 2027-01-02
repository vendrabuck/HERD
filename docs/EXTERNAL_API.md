# External Integration API and Webhooks

HERD exposes a stable, versioned external surface for automation, separate from
the internal endpoints the web UI calls. It has two halves:

- An inbound HTTP API under `/api/v1` for reserving and releasing devices from
  CI/CD pipelines and test-automation systems.
- Outbound webhooks that POST reservation lifecycle and device health events to
  endpoints you register, so external systems react to HERD instead of polling it.

The `/api/v1` surface is a thin facade owned by the `integration` service. It
forwards the caller's identity to the internal services, so RBAC, device-group
visibility, and ACL grants apply to an automation client exactly as they do to an
interactive user. The facade is decoupled from the internal UI endpoints on
purpose: internal refactors must not break v1 clients. See
[ARCHITECTURE.md](ARCHITECTURE.md) for where the `integration` service sits.

For the machine-readable contract, see
[api/v1-openapi.json](api/v1-openapi.json).

## Authentication for automation

Interactive users log in with a username and password and receive a JWT plus a
refresh token. A machine should not hold a user password or a refresh token.
Instead, an administrator mints a long-lived API token bound to a principal user,
and the machine exchanges that token for a short-lived access JWT whenever it
needs one. There is no refresh token on this path: when the access JWT expires,
the machine re-exchanges its API token.

Machine-token management lives in the auth service under `/api/auth/tokens`.

### 1. An admin mints an API token

`POST /api/auth/tokens` (admin or superadmin).

Request fields:

- `name` (string, required, 1 to 100 characters): a human label for the token.
- `principal_id` (UUID, required): the user the token acts as. An id that names no
  user returns `404` `Principal user not found`.
- `role` (one of `user`, `admin`, `superadmin`, required): the role the token
  grants. Neither the role nor the principal's own role may exceed the role of the
  admin who asks: that returns `403` `Cannot mint a token whose role or principal
  exceeds your own role`. A token's role can never exceed the principal's own role
  either; such a request returns `400` `Token role cannot exceed the principal's
  role`.
- `expires_at` (ISO 8601 datetime, optional): when the token stops working. Omit
  for a non-expiring token. A value without an offset is read as UTC. It must be
  after the server's current time: a value at or before it returns `422` with the
  message `expires_at must be in the future`, and no token is created. The server
  judges by its own clock when the request arrives, so choose an expiry well ahead
  of now (hours or days, not seconds): a value that is past on arrival, through
  clock skew or a slow request, is refused.

The response carries the raw token in the `token` field. It is shown exactly once
and is stored only as a hash, so it can never be retrieved again. Capture it at
creation time and store it as a secret in your CI/CD system.

```bash
curl -sS -X POST https://herd.example.com/api/auth/tokens \
  -H "Authorization: Bearer $ADMIN_JWT" \
  -H "Content-Type: application/json" \
  -d '{
        "name": "ci-pipeline",
        "principal_id": "00000000-0000-0000-0000-000000000001",
        "role": "user"
      }'
# 201 Created
# {
#   "id": "11111111-1111-1111-1111-111111111111",
#   "name": "ci-pipeline",
#   "principal_id": "00000000-0000-0000-0000-000000000001",
#   "role": "user",
#   "expires_at": null,
#   "token": "raw-token-shown-exactly-once"
# }
```

Admins can list tokens with `GET /api/auth/tokens` (metadata only: `id`, `name`,
`principal_id`, `role`, `is_active`, `expires_at`, `last_used_at`, `created_at`,
never the raw value or its hash) and revoke one with
`DELETE /api/auth/tokens/{id}` (idempotent: revoking a missing or already-revoked
token is a no-op).

The web UI does the same three things on **Administration, API Tokens**
(`/admin/api-tokens`, admin and superadmin only): the create dialog shows the raw
token once, with a copy button, and discards it when the dialog closes.

### 2. A machine exchanges the token for an access JWT

`POST /api/auth/tokens/exchange` (public, no authentication required).

```bash
ACCESS_JWT=$(curl -sS -X POST https://herd.example.com/api/auth/tokens/exchange \
  -H "Content-Type: application/json" \
  -d '{"token": "raw-token-shown-exactly-once"}' \
  | jq -r .access_token)
# 200 OK
# { "access_token": "<jwt>", "token_type": "bearer", "expires_in": 1800 }
```

The exchange mints a short-lived access JWT (`auth_source=api_token`) with no refresh
token. It carries the token's role, or the principal's current role when that is now the
lower of the two (for example after the principal was demoted). `expires_in` is the JWT
lifetime in seconds: 1800 at the default `ACCESS_TOKEN_EXPIRE_MINUTES` of 30.
Any failure (unknown, revoked, or expired token, or an inactive principal)
returns the same generic `401`, so the response never reveals which condition
failed.

### 3. The machine calls `/api/v1` with the access JWT

Send the access JWT as a bearer token on every `/api/v1` request:

```
Authorization: Bearer <access_jwt>
```

Because the role lives in the JWT, revoking the API token (or letting it expire)
stops new exchanges; already-issued access JWTs remain valid until they expire on
their own, which is why the access lifetime is kept short.

## Reserve and release

All reservation endpoints are under `/api/v1` and take the access JWT as a bearer
token. The facade forwards your JWT to the reservations service, so RBAC,
device-group visibility, and ACL grants are enforced downstream exactly as for an
interactive user. Upstream status codes are propagated unchanged (for example a
`403`, `404`, `409`, or `422` from reservations reaches you as the same status). When
the body of such an error is not JSON, the status is still unchanged and `detail` is the
fixed text `Upstream error`; before issue #2033 it was that body's own text.
An unreachable reservations service, or a success answer from it that the facade
cannot read, surfaces as `503` `Reservations service unavailable`. A create answered
`503` may still have booked the reservation (the facade timed out waiting, or could not
read reservations' answer): list your reservations before you retry. A retry for an
overlapping window that names an exclusive device is refused `409` while the first
booking still holds that device; non-exclusive devices are never conflict-checked, so
a retry without an exclusive device can book a second reservation. The `{id}` in every
`/api/v1/reservations/{id}` path must be a UUID; any other value is answered `422`
by the facade itself and never reaches reservations.

Write each path exactly as it is given here: `/api/v1/reservations/`, with a slash at its
end, is not a route and answers `404` `Not Found`.

A request body, path, or query that does not have the documented shape (a field
missing, a value of the wrong type, a body that is not JSON) is answered `422` with a
validation list, by the facade or by the reservations service behind it:
`{"detail": [{"type": ..., "loc": [...], "msg": ...}, ...]}`, each item exactly those
three keys. `loc` names where the problem is (`["body", "start_time"]`), and it names
the keys you sent; `msg` says what is wrong. No item carries the submitted value as a
field of its own, but `msg` can quote part of it: an unknown webhook event type is
named (`unknown event_types ['x']; allowed: ...`), and an invalid UUID's message names
the character at fault. Until issue #1455 each item also carried FastAPI's optional
`input` (the submitted value, for a missing field the whole body) and sometimes
`ctx`; both were optional in the published schema and are now gone (see Versioning
and deprecation policy).

A JSON request body that holds text which cannot be encoded as UTF-8, a lone surrogate
(a JSON escape such as `\ud800` that is not half of a valid pair), anywhere, in any
field or key, is answered `422` with a validation list of exactly one item,
`{"type": "string_unicode", "loc": ["body"], "msg": "Input should be a valid string,
unable to parse raw data as a unicode string"}`, which does not name the field, and
nothing is forwarded. A body that is not valid JSON but holds such an escape gets the
same answer rather than a JSON decoding error. A
character outside the Basic Multilingual Plane written as an escaped surrogate pair
(`\ud83d\udd11`) is one character and is accepted. Before issue #1459 such a body
reached the facade's own call to reservations and was answered `500`.

A window that reservations refuses (see [the create call](#post-apiv1reservations)) is
answered with a validation list too. Every other `422` for a reason of the reservations
service's own, on a request that has the documented shape, is not a validation list. Its
`detail` is a string, relayed as reservations wrote it, except for two refusals about the
topology, whose `detail` is an object with an `error` key: `topology_device_not_member`
(with `device_ids`, the topology's devices that are missing from the request) and
`topology_routing_intent_invalid` (with `invalid_routes` and `message`). An unknown
`purpose_category` is answered `Unknown purpose_category; allowed: <list>`, which names
the configured categories and not the value you sent (it quoted the value before issue
#1459). Other such strings can name a resource, such as a device that is not available.
The facade relays the `detail` of an error and nothing beside it: the ids and free
times that reservations answers next to some refusals (`conflicts` on a window conflict,
`missing_device_ids`, `unreachable_edges`) are not part of a v1 answer.

### POST /api/v1/reservations

Reserve one or more devices. Returns `201`. A template for dynamic instances cannot be
requested through v1.

Request fields:

- `device_ids` (list of UUID, required, 1 to 200 entries). A repeated id counts once.
  All devices must share one topology type, physical or cloud.
- `start_time` (ISO 8601 datetime, required). A value without an offset is read as UTC,
  here and in `end_time`.
- `end_time` (ISO 8601 datetime, required). It must be after `start_time`.
- `purpose` (string, optional, up to 2000 characters).
- `topology_id` (UUID, optional). Every device on the topology's canvas must be in
  `device_ids`.
- `topology_revision` (integer, optional): the `revision` of the topology as you read it,
  from `GET /api/cabling/topologies/{id}` with the same token. The reservation is then made
  only while the topology is still at that revision. Otherwise nothing is booked and the
  answer is `409` with `detail.error` `topology_changed` and the present revision in
  `detail.current_revision`, or `topology_gone` when the topology was deleted. Every write
  moves the revision, a rename included: read the topology again, check that it is still
  what you want, and send the new revision. Without the field, the topology is booked as it
  is stored when the request arrives, and one that was deleted is refused with the same
  `topology_gone`. A topology deleted while the request is being handled is refused so too;
  the reservation then stays in your list as `FAILED`, and you book again from another
  topology. A revision without a `topology_id` is `422`.
- `purpose_category` (string, optional): a lab purpose classification (issue
  #646 phase 1). Must be one of the server's configured categories, a list not
  currently enumerated by any `/api/v1` endpoint; an unrecognized value is
  rejected with `422` (`Unknown purpose_category; allowed: <list>`).
  Omit it, or pass `null`, to leave the reservation unclassified.

The window has three bounds, each an operator setting of the reservations service (the
defaults are given here; see [ENV_VARS.md](ENV_VARS.md)). A start more than 300 seconds
in the past is refused (`RESERVATION_START_GRACE_SECONDS`), as is a start more than 365
days ahead (`RESERVATION_MAX_START_AHEAD_SECONDS`, 0 for no bound) and a window longer
than 30 days (`RESERVATION_MAX_DURATION_SECONDS`, 0 for no bound).

Response (`V1ReservationResponse`): `id`, `status`, `device_ids`, `topology_id`,
`start_time`, `end_time`, `created_at`, `purpose_category`. `status` is a plain
string so the v1 contract does not couple to the internal status enum.
`purpose_category` is `null` when the reservation is unclassified.

The values of `status` today:

- `PENDING`: scheduled. The window is held and HERD activates the reservation when it
  starts. A booking that starts more than the start grace ahead begins here.
- `PENDING_PROVISION`: HERD is setting the reservation up.
- `ACTIVE`: the reservation has started and its devices are yours to use.
- `COMPLETED`: it ended, at its end time or by an early release.
- `CANCELLED`: it was cancelled.
- `FAILED`: it could not be set up, or its window ended before it started. A create
  whose setup fails is answered `503`, and the reservation then stands in your list as
  `FAILED`.

The last three are final.

### GET /api/v1/reservations

List the caller's own reservations, newest first by creation; a token with role admin or
superadmin gets its own account's reservations too, not everyone's. Query parameters
`skip` (default 0) and `limit` (default 50, max 500). Returns
`{ items, total, skip, limit }`.

### GET /api/v1/reservations/{id}

Fetch one of the caller's own reservations with its current status. Any other id is
`404` `Reservation not found`, whatever the token's role.

### DELETE /api/v1/reservations/{id}

Cancel a reservation. Returns `204`. A token with role admin or superadmin may cancel any
user's reservation; a token with role user gets `404` for a reservation of another
account. A reservation that has already ended is left as it is, and the answer is still
`204`.

### PUT /api/v1/reservations/{id}/release

Release an `ACTIVE` reservation early, freeing its devices before the scheduled end time.
Returns the `V1ReservationResponse`, with `status` `COMPLETED`. A reservation in any other
status is left as it is and answered `200` with the status it has, so read `status`
rather than the code; cancel a reservation that has not started. A token with role admin
or superadmin may release any user's reservation, as an admin can in the web app; a token
with role user may release only the reservations of the account it acts for. Reading one reservation
by id (`GET /api/v1/reservations/{id}`) stays owner only for every role.

### GET /api/v1/reservations/{id}/wiring-status

Read the reservation's layered per-connection wiring status: what HERD actually
applied to the hardware for this reservation, row by row, across all three
layers (ADR 0009). Read-only; allowed for any reservation status, so an ended
reservation's response is its as-built record. The owner may read it, and a token
with role admin or superadmin may read any reservation's; anyone else gets `404`.

Response:

- `reservation_id` (UUID).
- `last_applied_fork_version` (integer or null): the topology-fork version the
  hardware state was last reconciled to; null before the first apply.
- `frozen` (boolean): true once the reservation has ended and its wiring is
  torn down (no further builds will be applied).
- `connections`: one row per wiring-ledger entry. Common fields on every row:
  `id`, `switch_device_id`, `switch_name` (the switch's name, or null when HERD
  could not read it, for example because the switch has since been deleted),
  `layer`, `status` (`ACTIVE` applied, `RELEASED`
  removed, `FAILED` the driver call failed, or, while `in_progress` is true, the
  switch has not answered yet), `in_progress` (boolean: HERD is changing this
  row's line, so the row has not failed; after HERD was stopped during the change it
  stays true for up to 5 minutes, 7 for a port that was joining a VLAN, at the default
  driver timeout, and HERD then tries again by itself), `intended` (`ACTIVE` the row's
  last write was a build, `RELEASED` it was a release), `attempts`,
  `last_error` (string or null), `retryable` (boolean, read it on a `FAILED` row:
  true when HERD can try the row again, false when the recorded intent can no
  longer be applied and recovery is a topology re-save; it is false on every row
  that is not `FAILED`), `created_at`, `released_at`.
  Layer-specific fields, each null on a row of another layer:
  - `layer: "l1"` (switch cross-connect): `port_a`, `port_b`,
    `physical_connection_id` (UUID or null).
  - `layer: "l2"` (VLAN membership): `port`, `vlan_assignment_id`, `vlan`
    (integer, or null while the allocation is unresolved).
  - `layer: "l3"` (per-switch route pin): `route_count`.

The payload is relayed verbatim from the internal wiring surface and evolves
additively: treat unknown fields (and unknown `layer` values) as
forward-compatible extensions. The manual wiring retry channel is not exposed
through this API; retry is an interactive/operator action.

### Worked example: reserve, poll status, release

```bash
BASE=https://herd.example.com/api/v1
AUTH="Authorization: Bearer $ACCESS_JWT"

# Reserve, from now for eight hours (GNU date)
START=$(date -u +%Y-%m-%dT%H:%M:%SZ)
END=$(date -u -d '+8 hours' +%Y-%m-%dT%H:%M:%SZ)
RID=$(curl -sS -X POST "$BASE/reservations" -H "$AUTH" \
  -H "Content-Type: application/json" \
  -d "{
        \"device_ids\": [\"22222222-2222-2222-2222-222222222222\"],
        \"start_time\": \"$START\",
        \"end_time\":   \"$END\",
        \"purpose\":    \"nightly regression run\"
      }" | jq -r .id)

# Poll status until it is ACTIVE; stop on FAILED or CANCELLED
curl -sS "$BASE/reservations/$RID" -H "$AUTH" | jq .status

# Inspect the applied wiring, layer by layer
curl -sS "$BASE/reservations/$RID/wiring-status" -H "$AUTH" \
  | jq '.connections[] | {layer, status, last_error}'

# Release early when the job finishes
curl -sS -X PUT "$BASE/reservations/$RID/release" -H "$AUTH" | jq .status
```

## Webhooks

Register an HTTP endpoint and HERD will POST a signed JSON payload to it whenever
a subscribed event occurs. Subscription management is admin-only and
lives under `/api/v1/webhooks`.

The web UI does the same on **Administration, Webhooks** (`/admin/webhooks`, admin and
superadmin only): it registers a subscription with a generated signing key, shown once
with a copy button and discarded when the dialog closes, and lists, pauses, resumes,
and deletes subscriptions and shows each one's newest 100 delivery ledger rows. It
never sends `secret`; a receiver that needs a key of its own registers through the API.

### Registering an endpoint

`POST /api/v1/webhooks` (admin).

Request fields:

- `target_url` (string, required, up to 2048 characters): an `http://` or `https://`
  URL whose host resolves to public addresses only (see Destination rule below).
- `event_types` (list of string, required, at least one): the events to deliver.
- `secret` (string, optional, up to 512 characters): the shared HMAC secret. If
  omitted, HERD generates one and returns it in the creation response.
- `description` (string, optional, up to 1024 characters).

The creation response includes the `secret` exactly once. No other `/api/v1`
answer carries it, so capture it when you register. HERD keeps it encrypted in
its secrets service, named `webhook-signing-key-<subscription id>`, and stores only
a reference to it with the subscription. The key is a secret the integration service
manages: an admin sees it listed in the secrets service, but cannot reveal, replace,
or delete it there, and it cannot be used as a hypervisor credential; it is removed
when the subscription is deleted. When the secrets service cannot store it,
registration answers `503` with `{"detail": "Secrets service unavailable"}` and
stores nothing; retry the request.

```bash
curl -sS -X POST https://herd.example.com/api/v1/webhooks \
  -H "Authorization: Bearer $ADMIN_JWT" \
  -H "Content-Type: application/json" \
  -d '{
        "target_url": "https://ci.example.com/hooks/herd",
        "event_types": ["reservation.created", "reservation.failed"],
        "description": "notify the CI orchestrator"
      }'
# 201 Created; response includes the generated "secret" once.
```

### Destination rule

Every address the `target_url` host resolves to must be a public address.
Loopback, link-local, private (RFC 1918 and IPv6 unique-local), shared address
space (`100.64.0.0/10`), multicast, and unspecified addresses are refused, as is
a host that does not resolve. An IP literal host is judged as written.
Registration answers `422` with `{"detail": "target_url must resolve to a public
address"}` and stores nothing when the rule is not met.

The rule is checked again before every delivery, so a destination that later
resolves somewhere else is not sent to: that delivery is recorded with status
`failed` and `last_error` `destination not allowed`, and is not retried.

An operator admits internal destinations on purpose with the integration
service's `WEBHOOK_ALLOWED_HOSTS` setting: a comma-separated list of hostnames
(matched exactly against the URL host, case-insensitively) and CIDRs (an address
inside one is allowed). It is empty by default. See
[ENV_VARS.md](ENV_VARS.md#integration-service).

Other subscription endpoints (all admin):

- `GET /api/v1/webhooks`: list subscriptions (secret omitted).
- `GET /api/v1/webhooks/{id}`: one subscription (secret omitted). Every subscription
  answer carries `delete_pending`: true when a delete of it began and did not finish
  (see `DELETE` below).
- `PATCH /api/v1/webhooks/{id}`: pause or resume a subscription. The body is
  exactly `{"is_active": false}` or `{"is_active": true}`; any other field, or a
  value that is not a JSON boolean, is 422, and an unknown id is 404
  `Webhook not found`. The answer is the subscription (secret omitted). The
  delivery ledger is kept. A paused subscription receives no event handled after
  the change and nothing is queued for it, so resuming does not replay the events
  it missed. A delivery already under way when you pause (including its remaining
  retries) finishes and is recorded. A subscription registered before signing keys
  moved to the secrets service has no key: resuming it answers `409` with
  `{"detail": "This subscription has no signing key; delete it and register it
  again"}` and changes nothing. Resuming a subscription whose `delete_pending` is true
  answers `409` with `{"detail": "A delete of this subscription has not finished, so
  its signing key may be gone; delete it again"}` and changes nothing.
- `DELETE /api/v1/webhooks/{id}`: delete a subscription, its delivery ledger, and
  its signing key. When the secrets service refuses to remove the key because a
  hypervisor uses it as a credential (possible only for a hypervisor pointed at the
  key before signing keys became service-managed, while inventory still ran an older
  release during that upgrade, while an older release ran after a downgrade, or by a
  database row changed by hand), the answer is `409` with `{"detail": "The
  signing key of this subscription is the credential of at least one hypervisor in
  inventory; point each such hypervisor at another secret or delete it, then delete
  the subscription again"}`; the hypervisor keeps it until it is pointed at another
  secret or deleted (see `docs/TROUBLESHOOTING.md`). When the secrets service cannot remove the key for any
  other reason, the answer is `503` `Secrets service unavailable`. Either way the subscription is kept with
  `delete_pending` true: it receives no event handled after the delete began and
  cannot be resumed, and its key may already be gone (a timeout or a lost answer
  does not say whether the secrets service removed it). A delivery already under
  way when the delete began finishes and is recorded, as `failed` with `signing key
  not found` if the key is gone by then. Send the `DELETE` again to finish; it is
  safe to repeat. To stop deliveries but keep the record of what failed, pause it
  instead.
- `GET /api/v1/webhooks/{id}/deliveries`: the delivery ledger for a subscription
  (see Delivery semantics).

### Event types

A subscription may subscribe to any of:

- `reservation.created`
- `reservation.updated`
- `reservation.cancelled`
- `reservation.completed`
- `reservation.failed`
- `reservation.expiring_soon`
- `device.health_transition`

An unknown event type in `event_types` is rejected at registration.

`reservation.created` is sent when a reservation becomes `ACTIVE`, not when it is
booked: a scheduled reservation sends it at its start, and one cancelled before then
sends `reservation.cancelled` and never `reservation.created`. `reservation.completed` is sent for an early
release and for the scheduled end alike.

### Delivery payload

The body is the reservation lifecycle or device health event as JSON. Every
payload carries an `event` discriminator and an `event_id` (the stable
per-event id used for idempotency), plus event-specific fields.

Example `reservation.created`:

```json
{
  "event": "reservation.created",
  "event_id": "5f0b2c8e-1d4a-4b6e-9a3c-7e2f1d0c9b8a",
  "reservation_id": "33333333-3333-3333-3333-333333333333",
  "user_id": "00000000-0000-0000-0000-000000000001",
  "device_ids": ["22222222-2222-2222-2222-222222222222"],
  "topology_id": "44444444-4444-4444-4444-444444444444",
  "topology_type": "PHYSICAL",
  "start_time": "2026-07-01T09:00:00+00:00",
  "end_time": "2026-07-01T17:00:00+00:00",
  "purpose_category": null
}
```

Example `reservation.failed`:

```json
{
  "event": "reservation.failed",
  "event_id": "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
  "reservation_id": "33333333-3333-3333-3333-333333333333",
  "user_id": "00000000-0000-0000-0000-000000000001",
  "device_ids": ["22222222-2222-2222-2222-222222222222"],
  "topology_id": "44444444-4444-4444-4444-444444444444",
  "topology_type": "PHYSICAL",
  "purpose_category": null
}
```

Example `device.health_transition` (issue #831):

```json
{
  "event": "device.health_transition",
  "event_id": "c9d8e7f6-5a4b-4c3d-9e2f-1a0b9c8d7e6f",
  "device_id": "22222222-2222-2222-2222-222222222222",
  "device_name": "switch-lab-01",
  "old_status": "UNREACHABLE",
  "new_status": "UNREACHABLE",
  "transition_kind": "bad_news",
  "consecutive_failures": 3,
  "last_run_id": "55555555-5555-5555-5555-555555555555",
  "timestamp": "2026-07-01T09:05:00+00:00"
}
```

`transition_kind` says what a `device.health_transition` event means. `bad_news` is sent
once, when the number of failed polls in a row reaches
`HEALTH_POLL_MAX_CONSECUTIVE_FAILURES` (3 by default); `recovery` is sent when a poll
succeeds after a failure for which `bad_news` was sent, and for no other failure.
`old_status` and `new_status` are the results of the last two polls (`HEALTHY`,
`DEGRADED`, `UNREACHABLE`, or `UNKNOWN` before the first), so a `bad_news` event
usually names a failing status in both: decide on `transition_kind`, not on a change
between the two. `device_name` is the device's id when its name could not be read. The
event is sent only while execution's `HEALTH_POLL_NOTIFY_ENABLED` is true, the default.

Field sets vary by event. `reservation.cancelled` and `reservation.completed` have the
fields of `reservation.failed`. `reservation.updated` carries `reservation_id`,
`user_id`, `device_ids` (the set after the edit), `added_device_ids`,
`removed_device_ids`, `end_time_changed`, and `end_time`, which is `null` unless the
edit changed it; it has no `topology_id` or `topology_type`. `reservation.expiring_soon`
carries `reservation_id`, `user_id`, `device_ids`, and `end_time`. In every
`reservation.*` event `user_id` is the reservation's owner, also when an admin made the
change; `device.health_transition` names no user. Every
`reservation.*` lifecycle event additionally carries `purpose_category` (issue
#646 phase 1): the reservation's lab purpose classification at the moment the
event was staged, or `null` when unclassified. There is no dedicated event for
a purpose_category edit made through the interactive UI (the PATCH endpoint is
not part of this v1 API); an edit rides the next lifecycle event for that
reservation instead. `device.health_transition` carries no `purpose_category`;
it is a device-level event, not a reservation lifecycle event. Treat the
payload as additive: read the fields you need by name and ignore any you do
not recognize.

### Verifying the signature

Every delivery carries an `X-HERD-Signature` header of the form
`sha256=<hex>`, where `<hex>` is the lowercase hex HMAC-SHA256 of the exact
request body bytes, keyed by the subscription secret. Recompute it over the raw
body and compare with a constant-time check before trusting the payload.

```python
import hashlib
import hmac


def verify(raw_body: bytes, header_value: str, secret: str) -> bool:
    """Return True if X-HERD-Signature matches the body, else False.

    `raw_body` must be the exact bytes received, not a re-serialized dict:
    re-encoding can reorder keys or change whitespace and break the HMAC.
    """
    if not header_value.startswith("sha256="):
        return False
    sent = header_value[len("sha256=") :]
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sent, expected)
```

A Flask receiver would call it as:

```python
@app.post("/hooks/herd")
def receive():
    raw = request.get_data()  # raw bytes, before any JSON parse
    sig = request.headers.get("X-HERD-Signature", "")
    if not verify(raw, sig, WEBHOOK_SECRET):
        abort(401)
    event = json.loads(raw)
    handle(event)
    return "", 200
```

### Delivery semantics

- At-least-once. A delivery can arrive more than once (for example after a
  message redelivery), so your receiver must be idempotent. A slow receiver
  alone does not cause a duplicate: the consumer keeps its message alive while
  a delivery is in flight. A crash of HERD during a POST still can, which is why
  deduping on `event_id` stays your job.
- Idempotent on `event_id`. HERD itself dedupes per `(subscription, event_id)`:
  once an event is `delivered` to a subscription, a redelivery of that event is
  skipped. Use the payload `event_id` as your own idempotency key too.
- Retried with backoff. A timeout, connection error, or non-2xx response is
  retried with exponential backoff, up to `WEBHOOK_DELIVERY_ATTEMPTS` attempts in all (4
  by default), each bounded by `WEBHOOK_DELIVERY_TIMEOUT_SECONDS` (10 by default). The
  waits between attempts are 0.5, 1, and 2 seconds at the default, so a receiver that
  refuses connections for longer than about 4 seconds misses the event. Redirects are not
  followed: a `3xx` answer counts as a failed attempt, so register the final URL.
- Dead-lettered on exhaustion. When the retries are exhausted, HERD records a
  ledger row with status `dead`. A failing endpoint never blocks delivery to
  other subscriptions and never stalls the event stream.
- Return 2xx promptly. Your endpoint should acknowledge quickly and do slow work
  asynchronously; a slow receiver is bounded by the delivery timeout and counts
  as a failed attempt.
- Never unsigned. HERD reads the subscription's signing key before each delivery.
  When the key is gone (for example deleted from the secrets service), nothing is
  sent and the row is `failed` with `signing key not found`. When the key cannot be
  read at that moment, nothing is sent, the row is `failed` with
  `signing key unavailable`, and the event is retried a few times with growing
  delays; a retry skips every subscription that already received the event.

Inspect what happened with `GET /api/v1/webhooks/{id}/deliveries` (admin), newest
first. The query parameter `limit` sets how many rows are answered (default 100; a
value outside 1 to 500 is taken as the nearer bound). Each ledger row carries `id`,
`subscription_id`, `event_id`, `event_type`, `status` (`delivered`,
`dead`, or `failed` when the destination was not allowed or the signing key could
not be used), `attempts`, `response_status`, `last_error`, `created_at`, and
`delivered_at`. `last_error` is one of `upstream answered HTTP <status>` (the
receiver answered with a non-2xx status), `delivery failed (<ErrorClass>)` (no
answer, for example `ConnectError` or `ReadTimeout`), `destination not allowed`,
`signing key not found`, or `signing key unavailable`.

## Versioning and deprecation policy

`/api/v1` is a frozen contract. The v1 request and response schemas are declared
independently of the internal services and are guarded by a contract snapshot
test, so an internal refactor cannot silently change the external shape. Only
additive, backward-compatible changes ship within v1: new optional request
fields and new response fields. Renaming or removing a field, retyping one, or
changing required-ness is a breaking change and does not ship under v1.

One removal has shipped within v1, as a security fix: the optional `input` and `ctx`
keys of a validation error item (issue #1455). They echoed the submitted body, which
could hold a webhook signing secret, and neither was ever in the item's `required`
set, so a client reading the published schema already had to handle their absence.
The required `type`, `loc`, and `msg` are unchanged.

Breaking changes ship under a new version prefix (`/api/v2`) that runs alongside
the existing version. When a successor version reaches general availability, the
superseded version stays supported for at least 6 months, with the deprecation
announced in the release notes and a removal date stated there. Clients should
pin to a version prefix and migrate within the window.

The published machine-readable contract for the current version is
[api/v1-openapi.json](api/v1-openapi.json).
