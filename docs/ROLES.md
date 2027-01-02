# HERD: Roles and Permissions

HERD uses three roles. Every authenticated user holds exactly one role, which is encoded
in their JWT access token and enforced independently by each service.

Inside the auth service itself, every authorization decision uses the effective role:
the lower of the JWT's role claim and the account's current database role, ranked
user, admin, superadmin. This matters for the machine-token exchange
(`POST /tokens/exchange`, see `docs/ARCHITECTURE.md`'s Machine-token exchange note),
which can mint a JWT carrying a role lower than the owning account's database role; the
auth service now holds that token to its lower claimed role for every gate it enforces
(listing users, changing a role, group and directory-sync administration, minting
further tokens), not to the account's own role. A missing, empty, or unrecognized role
claim is treated as user. Demoting an account's database role takes effect immediately
inside the auth service; every other service still trusts the claim in whatever JWT is
presented, so a demotion there takes effect only once that token expires and a new one
is issued with the lower role.

The web UI and the API do not always offer the same thing. Where they differ, this page
describes the API, because the API decides, and "Where the web UI and the API differ"
below lists the differences.

The configuration page (`/config`) is outside the role system: it has one password of its
own, `CONFIG_ADMIN_PASSWORD`, and no HERD role opens it or is needed for it (see
"Configuration service" below).

---

## Roles at a Glance

| Capability | User | Admin | Superadmin |
|---|:---:|:---:|:---:|
| Register and log in | yes | yes | yes |
| Browse device inventory | devices they can see | yes | yes |
| Browse templates and drivers | yes (dynamic templates: only those visible to them) | yes | yes |
| Build topology diagrams | yes | yes | yes |
| Create and cancel reservations | yes | yes | yes |
| List every user's reservations (`GET /reservations/?all=true`) | | yes | yes |
| Cancel any user's reservation | | yes | yes |
| Edit (devices, end time, purpose, topology) or release any user's reservation | | yes | yes |
| Declare or clear a long-running test on a reservation | owner | owner | owner |
| View reservation calendar | reservations whose every device they can see | yes | yes |
| Ask whether devices are free over a window (`POST /reservations/availability`) | devices they can see | yes | yes |
| View backend connections | those with an end on a device they can see | yes | yes |
| Generate a topology with AI and commit the proposal (when an AI provider is configured) | yes | yes | yes |
| Use the AI assistant on a reservation (when an AI provider is configured) | owner | owner | owner |
| Suggest a template's vendor and model with AI | | yes | yes |
| Create, update, delete templates | | yes | yes |
| Upload, update, delete drivers | | yes | yes |
| Draft recipes with AI (gated by AI_RECIPE_AUTHORING_ENABLED) | | yes | yes |
| Draft, confirm, and read plans of new devices, and ask for the structure of a new device template, with AI (gated by AI_ADMIN_ASSISTANT_ENABLED) | | yes | yes |
| Register, update, delete hypervisors | | yes | yes |
| Add devices to inventory | | yes | yes |
| Update devices in inventory | | yes | yes |
| Remove devices from inventory | | yes | yes |
| Create, update, delete ports | | yes | yes |
| Create backend connections (cabling) | | yes | yes |
| Share a chain of switch-to-switch connections, or make it exclusive | | yes | yes |
| Delete backend connections | | yes | yes |
| Create and clone topologies | yes | yes | yes |
| Update, delete topologies, and restore a version (creator or admin) | creator | yes | yes |
| Create and use topology templates | yes | yes | yes |
| Update, delete topology templates (creator or admin) | creator | yes | yes |
| Bulk export and import devices and templates | | yes | yes |
| Bulk export and import topologies | yes (import updates: creator only) | yes | yes |
| List user groups (no member details) | yes | yes | yes |
| View group details and member emails | | yes | yes |
| Create, update, delete groups | | yes | yes |
| Add and remove group members | | yes | yes |
| Bulk add and remove group members | | yes | yes |
| Check ACL permissions | their own | any user's | any user's |
| Create, view, delete ACL grants | | yes | yes |
| List secrets and read their metadata | with a `view` or `manage` grant | yes | yes |
| Reveal a secret's value | with a `manage` grant | yes | yes |
| Create, update, delete secrets, and rotate the encryption key | | yes | yes |
| Read a device's configuration versions and apply jobs | devices they can see | yes | yes |
| Create, restore, or schedule a device configuration, and confirm a dry run | with a `manage` grant, or while their own active reservation holds the device | yes | yes |
| Apply a device configuration immediately | with a `manage` grant | yes | yes |
| Create, update, delete device groups | | yes | yes |
| Manage device group devices and permissions | | yes | yes |
| View execution runs (unscoped) | | yes | yes |
| View execution runs for an owned reservation (runs on devices the user can see) | yes | yes | yes |
| Execute drivers | `configure` only, with a `manage` grant on the device | yes | yes |
| Retry failed execution runs | | yes | yes |
| Re-drive an ended reservation's pinned release wiring rows | | yes | yes |
| View device health snapshot (single device; users: devices they can see) | yes | yes | yes |
| List device health snapshots (all devices) | | yes | yes |
| Set `poll_interval_seconds` on a device or template | | yes | yes |
| Set a reservation's purpose category | creator | yes | yes |
| Review, accept, dismiss, backfill, or trigger AI purpose suggestions | | yes | yes |
| View the utilization report | | yes | yes |
| Register, pause, and delete outbound webhooks | | yes | yes |
| Create, list, and revoke API tokens (never above the caller's own role) | | yes | yes |
| Map directory groups and run the directory sync | | yes | yes |
| List all user accounts | | yes | yes |
| Edit an account's name, contact email, and phone | their own | any | any |
| Activate or deactivate an account (never deactivate their own or the superadmin's) | | yes | yes |
| Promote a user to admin | | | yes |
| Demote an admin to user | | | yes |
| Rewrite the single sign-on issuer of every linked account, list one single sign-on account's relink candidates, or relink it to a named identity | | | yes |

---

## Role Descriptions

### User (default)

All accounts created through `POST /api/auth/register` receive the `user` role automatically.

A user can:
- Browse the devices they can see (see Device Group Management below), with optional filters (type, topology, availability status)
- Drag devices onto the topology canvas and build L1/L2/L3 connection diagrams
- Save a topology as a template, and start a topology from any template
- Create reservations for one or more devices they can see, over a chosen time window
- Edit, cancel, or early-release their own reservations, and edit the live topology of an active one
- Generate a topology with AI, and use the AI Assistant on their own reservations, when an AI provider is configured
- Read a device's configuration history, and create, restore, or schedule a configuration while their own active reservation holds the device or a grant lets them manage it
- View backend cabling connections with an end on a device they can see (read-only)
- Check ACL permissions on resources (own permissions)
- List resources accessible to them via ACL grants
- Edit their own profile (name, contact email, phone) on Settings

A user cannot:
- Add, modify, or remove devices, ports, templates, or drivers
- Create, remove, or change the sharing of backend cabling connections
- Create, update, or delete user groups
- Add or remove group members
- Create, view, or delete ACL grants
- View or manage other users' accounts
- Open any page of the Administration menu, or the Reporting page

### Admin

The `admin` role is granted by the superadmin. An admin has all user capabilities plus:

- Add new devices to the inventory (`POST /api/inventory/devices`)
- Update device details or status (`PUT /api/inventory/devices/{id}`)
- Remove devices from the inventory (`DELETE /api/inventory/devices/{id}`)
- Bulk export and import devices and templates (`GET /api/inventory/devices/export`, `POST /api/inventory/devices/import`, `GET /api/inventory/templates/export`, `POST /api/inventory/templates/import`), and rehearse an import of both without writing (`POST /api/inventory/import/rehearsal`)
- Create backend connections between device ports (`POST /api/cabling/connections`)
- Remove backend connections (`DELETE /api/cabling/connections/{id}`)
- Share a chain of switch-to-switch connections, or make it exclusive again (`PATCH /api/cabling/connections/{id}`), and read the chain a change would act on (`GET /api/cabling/connections/{id}/sharing-chain`)
- Create, update, and delete user groups (`POST/PUT/DELETE /api/auth/groups`)
- Add and remove group members (`POST/DELETE /api/auth/groups/{id}/members`)
- Bulk add and remove group members (`POST /api/auth/groups/{id}/members/bulk`, `POST /api/auth/groups/{id}/members/bulk-remove`)
- Create, view, and delete ACL grants (`POST/GET/DELETE /api/acl/grants`)
- Create, update, and delete device groups (`POST/PUT/DELETE /api/inventory/device-groups`)
- Manage device group devices and permissions (bulk add/remove endpoints)
- Create, update, and delete ports, templates, drivers, and hypervisors
- Create, update, delete, and reveal secrets, and rotate the encryption key (`/api/secrets`)
- Register, pause, and delete outbound webhooks (`/api/v1/webhooks`)
- Create, list, and revoke API tokens (`/api/auth/tokens`), for a principal and a role no higher than their own
- Map directory groups to HERD groups and run the directory sync (`/api/auth/admin/ldap-sync`)
- Read the utilization report (`GET /api/reservations/reports/utilization`) and work the Purpose Review queue
- View execution runs (`GET /api/execution/runs`, `GET /api/execution/runs/{id}`)
- Manually execute driver actions (`POST /api/execution/execute`)
- Retry failed execution runs (`POST /api/execution/runs/{id}/retry`)
- Re-drive the pinned release wiring rows of an ended reservation (`POST /api/execution/reservations/{id}/wiring/redrive-pinned-releases`, issue #1199)
- Settle by hand a failed wiring row of an ended reservation that HERD drives no more (`POST /api/execution/reservations/{id}/wiring/{layer}/{row_id}/settle`), after checking the switch
- Edit, cancel, and release any user's reservation, in the statuses its owner may: its devices, end time, and purpose text (`PATCH /api/reservations/{id}`), its topology fork (the `/fork` routes, from the editor's Edit topology), wiring retry, cancel, and early release (issue #2164). The reservation stays its owner's: the row's `modified_by` names the admin, and the owner is notified as for their own change. A device added to another user's reservation must be one that user can see; an owner who is an admin or superadmin sees every device (RES-PATCH-7). The long-running declaration and the AI Assistant stay the owner's alone, and `GET /api/reservations/{id}` still answers only the owner; the page reads another user's reservation for an admin through the all-reservations list with the exact `id` filter.
- List all registered user accounts (`GET /api/auth/users`), edit any account's profile, and activate or deactivate an account

Backend connections represent physical cables or virtual links between devices.
These are created by admins after a topology has been agreed and are not something
end-users configure themselves.

"View backend connections" is filtered by device visibility for a non-admin: the
list returns only connections with at least one end on a device the user can see
(issue #719), and the single read `GET /api/cabling/connections/{id}` follows the
same rule, answering a connection with no visible end with the same `404
Connection not found` an unknown id gets (issue #1008). Admins are unfiltered. If
the visibility lookup cannot be answered, both reads fail closed with a 503.
Both reads answer a connection's `notes` to an admin or superadmin only; for anyone else
the field is null. The connection's other stored fields are answered to both.
The list also names the device at each end of the connections it returns and says
whether the caller may read it (issue #2154). A device they may not read is named only
when the connection's other end is a device under test they can see (a device whose
driver is a `Management` one): a user reads what their own device under test is cabled
to, and a switch their group shares, or anything else that is not a device under test,
does not name the hidden devices behind it (their names are null). Of a device they may not read, a
connection carries its id and the port the cable is on, which it always held, that they
may not read it, and its name under that rule; no status, template, type, group, or other
port. Their device visibility does not change, and a device they hold no visible cable to
is never named.

### Superadmin

There is exactly one superadmin account per deployment. It is created automatically
on first startup from environment variables (see Setup below) and cannot be created
or removed through the API.

The superadmin has all admin capabilities plus:

- Set any user's role to `user` or `admin` (`PUT /api/auth/users/{id}/role`)
- Create an API token with the superadmin role, or for the superadmin account (`POST /api/auth/tokens`)
- Recover single sign-on accounts (issue #1399, API only): rewrite the issuer of every
  linked identity under one issuer (`POST /api/auth/admin/federated-identities/rewrite-issuer`),
  relink one `oidc` account to a named identity
  (`PUT /api/auth/users/{id}/federated-identity`), and list the relink candidates its
  refused sign-ins left (`GET /api/auth/users/{id}/federated-identity/candidates`); see
  Admin Management below

The superadmin's own role cannot be changed via the API. Demoting the superadmin
requires direct database access, which is intentional.

---

## Setup: Creating the Superadmin

Set the following three environment variables before starting the stack for the
first time. All three must be non-empty for the account to be created, the email must
pass the registration email rule, with an exception for a local domain name such as
`admin@localhost` ([ENV_VARS.md](ENV_VARS.md#auth)), and the password must pass the
registration password rules (8 to 72 characters, no NUL character); a value that breaks
one creates no account, and auth logs one ERROR naming the rule.

```
SUPERADMIN_EMAIL=superadmin@example.com
SUPERADMIN_USERNAME=superadmin
SUPERADMIN_PASSWORD=a-strong-password
```

These are read by the auth service on startup. If a superadmin already exists,
the seed step is skipped; subsequent restarts are safe. The password is stored
as a bcrypt hash; the plaintext value in the environment file is only needed
for the initial creation.

On first run:

```bash
make init   # creates .env; seeds admin@localhost and admin, prints the generated password once
make up
```

To choose the three values yourself, `cp .env.example .env` and set `SUPERADMIN_EMAIL`,
`SUPERADMIN_USERNAME`, and `SUPERADMIN_PASSWORD` before `make up` (`make init` then
fills the rest and leaves values you set alone).

After the stack is running, log in as the superadmin through the normal login endpoint:

```
POST /api/auth/login
{ "email": "superadmin@example.com", "password": "a-strong-password" }
```

---

## Admin Management (Superadmin Operations)

Role management endpoints require a superadmin JWT. Listing users requires
admin or superadmin.

### List all users

```
GET /api/auth/users
Authorization: Bearer <admin-token>
```

Returns a page of user accounts with their current role: `items`, `total`, `skip`, and
`limit` (default 50, at most 500). The lists of groups, grants, devices, device groups,
templates, drivers, hypervisors, topologies, and execution runs answer the same shape; the
lists of ports, secrets, and API tokens are plain arrays. Available to admin and
superadmin roles.

### Promote a user to admin

```
PUT /api/auth/users/{user_id}/role
Authorization: Bearer <superadmin-token>
Content-Type: application/json

{ "role": "admin" }
```

### Demote an admin back to user

```
PUT /api/auth/users/{user_id}/role
Authorization: Bearer <superadmin-token>
Content-Type: application/json

{ "role": "user" }
```

Rules enforced by the API:
- The `superadmin` role value cannot be set via the API.
- The superadmin cannot change their own role.
- The superadmin's role cannot be changed by anyone through the API.
- The superadmin cannot be deactivated by anyone through the API
  (`POST /users/{id}/deactivate` answers 400); `activate` has no such
  carve-out, so an inactive superadmin row is always recoverable in one call.
- Nobody can deactivate their own account (409). An admin may deactivate another admin.

### API tokens (admin or superadmin)

```
POST   /api/auth/tokens
GET    /api/auth/tokens
DELETE /api/auth/tokens/{token_id}
Authorization: Bearer <admin-token>
```

An API token lets a machine act as an existing account (its principal), with a role that
is at most the principal's. The caller may mint only up to their own rank: a role or a
principal above it is refused with 403 `Cannot mint a token whose role or principal
exceeds your own role`, so only the superadmin mints a superadmin token. The raw token is
in the create answer and is never shown again. Any admin lists and revokes every token,
whoever created it. `POST /api/auth/tokens/exchange` takes the raw token, needs no login,
and answers a short-lived access token carrying the lower of the token's role and the
account's current one; every failure is the same 401 `Invalid or expired token`.

### Rewrite the single sign-on issuer (superadmin, any auth mode)

```
POST /api/auth/admin/federated-identities/rewrite-issuer
Authorization: Bearer <superadmin-token>
Content-Type: application/json

{ "old_issuer": "https://idp.example.com/realms/herd",
  "new_issuer": "https://idp.example.com/realms/herd/",
  "dry_run": true }
```

Moves every single sign-on identity whose issuer is exactly `old_issuer` to
`new_issuer`, for a planned `OIDC_ISSUER` change whose provider keeps each person's
`sub`. `dry_run` is required. Answers `{dry_run, matched, conflicts, rewritten,
collisions, collisions_truncated}`, where `collisions` lists up to 50 colliding subjects
as account id pairs `{old_issuer_account_id, new_issuer_account_id}`; 400 when the two
issuers are equal; 409, nothing changed, when any subject already has an identity under
`new_issuer`, with the fixed `detail` beside `conflicts`, `collisions`, and
`collisions_truncated`. The full procedure is in
[OPERATIONS.md](OPERATIONS.md), "Changing the OIDC issuer".

### Relink a single sign-on account (superadmin, any auth mode)

```
PUT /api/auth/users/{user_id}/federated-identity
Authorization: Bearer <superadmin-token>
Content-Type: application/json

{ "issuer": "https://idp.example.com/realms/herd", "subject": "<the person's new sub>" }
```

or `{ "candidate_id": "<id from the candidates list>" }`, exactly one of the two forms.
Replaces the `oidc` account's identity with exactly that pair, so a person whose
provider reissued their `sub` signs in to the account they already have, and discards
the account's relink candidates. Answers the identity `{user_id, issuer, subject,
created_at, last_login_at}`; 404 for an unknown account or a candidate that is not a
live candidate of this account; 409 for a local or LDAP account (never linked) and for
a pair another account holds; 422 for both forms or neither.

### List a single sign-on account's relink candidates (superadmin, any auth mode)

```
GET /api/auth/users/{user_id}/federated-identity/candidates
Authorization: Bearer <superadmin-token>
```

Answers `{user_id, captured_total, candidates: [{id, issuer, fingerprint, created_at,
last_seen_at, expires_at, attempts}]}`: the identities of sign-ins refused in the last
24 hours because their email is this account's, newest first, never the subject. A
candidate shows only that someone signed in at the provider with an account carrying
that email; confirm with the person out of band before relinking by one (see
[OPERATIONS.md](OPERATIONS.md)). Nothing ever links an account by email. See [OPERATIONS.md](OPERATIONS.md), "A
user's first single sign-on login is refused as a collision".

All three routes refuse an admin (403). In single sign-on mode the superadmin signs in
through `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN` or a superadmin API token.

---

## Group Management (Admin Operations)

Groups allow organizing users into teams. Any authenticated user can list groups
by name, but only an admin or superadmin can view a group's details and member
list (member emails are not exposed to a plain user). Creating, updating,
deleting groups and managing membership requires admin or superadmin role.

### List all groups

```
GET /api/auth/groups
Authorization: Bearer <any-authenticated-token>
```

Returns a page of groups with id, name, description, created_by, created_at.

### Get group details (with members)

```
GET /api/auth/groups/{group_id}
Authorization: Bearer <admin-or-superadmin-token>
```

Admin or superadmin only. Returns group info plus a `members` array with
user_id, username, email, added_at.

### Create a group

```
POST /api/auth/groups
Authorization: Bearer <admin-token>
Content-Type: application/json

{
  "name": "Lab Team Alpha",
  "description": "Primary lab testing team"
}
```

Returns HTTP 201. Group names must be unique (409 on duplicate).

### Update a group

```
PUT /api/auth/groups/{group_id}
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "name": "Renamed Team", "description": "Updated description" }
```

Both fields are optional; omitted fields are unchanged.

### Delete a group

```
DELETE /api/auth/groups/{group_id}
Authorization: Bearer <admin-token>
```

Returns HTTP 204. All memberships are removed via cascade.

### Add a member

```
POST /api/auth/groups/{group_id}/members
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "user_id": "uuid-of-user" }
```

Returns HTTP 201. Returns 404 if user or group not found, 409 if already a member.

### Remove a member

```
DELETE /api/auth/groups/{group_id}/members/{user_id}
Authorization: Bearer <admin-token>
```

Returns HTTP 204. Returns 404 if membership does not exist.

### Bulk add members

```
POST /api/auth/groups/{group_id}/members/bulk
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "user_ids": ["uuid-1", "uuid-2", "uuid-3"] }
```

Returns `{"added": 2, "skipped": 1}`. Skipped members are already in the group.
Returns 404 `Users not found: <ids>` and adds nobody when any id has no account
(the first ten unknown ids are listed, the rest counted as `and N more`).

### Bulk remove members

```
POST /api/auth/groups/{group_id}/members/bulk-remove
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "user_ids": ["uuid-1", "uuid-2"] }
```

Returns `{"removed": 1, "not_found": 1}`.

### Default "Not Grouped" group

A group named "Not Grouped" is automatically created on auth service startup.
A new account is auto-assigned to this group, whether it is registered or created at a
first directory or single sign-on login or by the directory sync. The superadmin of a first
startup is not: that account is created before the group is. Adding a user to any other
group takes them out of it; removing them from their last group does not put them back.

### Read a user's groups

```
GET  /api/auth/groups/user/{user_id}
POST /api/auth/groups/users/groups
Authorization: Bearer <any-authenticated-token>
```

The groups of one user, or of many (`{"user_ids": [...]}`, at most 500, answered as a map by
user id). Open to any signed-in account, for any user id (IAM-GROUP-10 in
`docs/specs/identity-and-access.md`). An unknown id answers an empty list.

---

## ACL Grant Management

The ACL service provides resource-level access control via group-based grants. Grants
tie a user group to a specific resource (device, topology, reservation, or secret) with a
permission level ("view" or "manage"). "manage" implies "view": a check for "view"
permission also succeeds when the group has "manage".

### List grants

```
GET /api/acl/grants
Authorization: Bearer <admin-token>
```

Supports query filters: `group_id`, `resource_type`, `resource_id`. A `resource_type`
outside the values a grant takes answers 422, as the check does, never an empty list;
leaving the filter out lists every type.

### Create a grant

```
POST /api/acl/grants
Authorization: Bearer <admin-token>
Content-Type: application/json

{
  "group_id": "uuid-of-group",
  "resource_type": "device",
  "resource_id": "uuid-of-device",
  "permission": "manage"
}
```

Returns HTTP 201. Returns 409 if the exact grant already exists.
`resource_type` values: `device`, `topology`, `reservation`, `secret`.
`permission` values: `view`, `manage`.

### Secrets service permissions

The secrets service (`/api/secrets`) gates on the `secret` resource type:

| Endpoint | user (no grant) | user + `view` | user + `manage` | admin |
|---|---|---|---|---|
| `GET /api/secrets/secrets` | empty list | listed | listed | all |
| `GET /api/secrets/secrets/{id}` | 404 | metadata | metadata | metadata |
| `GET /api/secrets/secrets/{id}/value` | 404 | 403 | plaintext | plaintext |
| create, update, delete, `POST /api/secrets/keys/rotate` | 403 | 403 | 403 | allowed |

An admin here is an admin or a superadmin; the ACL service is not asked about them. For
anyone else a grant that cannot be read counts as no grant, so the list is empty and the
reads answer 404 while the ACL service is out. The Secrets page of the Administration menu
is admin-only and never shows a stored value: the reveal is API only, and a non-admin's
grants have no page.

A caller with no grant gets 404 (existence is not confirmed); a `view` caller
requesting plaintext gets 403. `GET /api/secrets/internal/secrets/{id}/value`
is service-to-service only (`X-Internal-Token`; 403 on a missing or wrong
token), as are the internal create and delete a service uses for the secrets it
manages. A secret a service manages (a webhook signing key, `managed_by` set) is
listed and read as metadata like any other, but nobody reveals, changes, or removes it
here: its reveal answers 409 to an admin and to a `manage` holder, and its update and
delete answer 409 to an admin. The refusals in the table come first, so a caller without
`manage` still gets the 404 or 403 above, and a non-admin's update or delete is 403.

### Delete a grant

```
DELETE /api/acl/grants/{grant_id}
Authorization: Bearer <admin-token>
```

Returns HTTP 204.

### Check permission (authenticated user)

```
POST /api/acl/check
Authorization: Bearer <any-authenticated-token>
Content-Type: application/json

{
  "user_id": "uuid-of-user",
  "resource_type": "device",
  "resource_id": "uuid-of-device",
  "permission": "view"
}
```

Resolves the user's group memberships via the auth service, then checks for a
matching grant. Returns `allowed`, true or false, and `grants`, the matching grants. When the auth
service does not answer, it returns 503 `Could not read the user's groups, so the
permission was not checked. Retry the request.` instead of a `false` nobody
established; the batch check and the resource list below do the same (issue #2254).

These endpoints are self-service: a non-admin caller may only query its own
`user_id`. A request whose `user_id` does not match the caller's token returns
403. Admins and superadmins may introspect any user's permissions. The same rule
applies to `/api/acl/check/batch` and `/api/acl/resources`.

### Batch check permissions

```
POST /api/acl/check/batch
Authorization: Bearer <any-authenticated-token>
Content-Type: application/json

{
  "user_id": "uuid-of-user",
  "resource_type": "device",
  "resource_ids": ["uuid-1", "uuid-2"],
  "permission": "view"
}
```

Returns a map of resource_id to boolean.

### List accessible resources

```
GET /api/acl/resources?user_id=<uuid>&resource_type=device&permission=view
Authorization: Bearer <any-authenticated-token>
```

Returns resource IDs the user can access with the given permission level. A
`resource_type` or `permission` outside the values a grant takes answers 422, as
the check does, never an empty list.

### Check a permission (internal)

```
POST /api/acl/internal/check
X-Internal-Token: <internal-api-token>
Content-Type: application/json

{
  "user_id": "uuid-of-user",
  "resource_type": "device",
  "resource_id": "uuid-of-device",
  "permission": "manage"
}
```

Same evaluation and response shape as `POST /check`, for a caller with no user JWT to
forward (issue #704): inventory's apply-job scheduler re-checks a job creator's
authority at fire time with only the creator's user_id. Group membership is resolved
through auth's `GET /internal/users/{user_id}/groups` (below) instead of the
forwarded-JWT `GET /groups/user/{id}`. An unknown or inactive account yields
`allowed: false`; when auth does not answer, the route returns the 503 above, so the
scheduler can tell "not authorized" from "not known" (issue #2254). Internal-token only.

### Reservation-owner widening for device-config writes

Inventory's config-version and apply-job write endpoints (`POST /devices/{id}/config-versions`,
`POST /devices/{id}/config-versions/{vid}/restore`,
`POST /devices/{id}/config-versions/{vid}/schedule`, `POST /apply-jobs/{id}/confirm`)
require `manage` on the target device. As of iter 3, this check is widened: a caller
who owns a currently-active reservation that includes the device also passes. The
inventory service makes a second hop to the reservations service at
`GET /api/reservations/internal/active?user_id=…&device_id=…` to answer the ownership
question.

This matches the iter-2 precedent on `GET /api/execution/runs`, where reservation
ownership opened a path previously gated to admins. The trade-off is explicit:
during a user's own active reservation window, that user is treated as effectively
administering their reserved devices. Admins who want to keep these writes, the AI
assistant's included, off-limits for specific devices can take the device out of the
device groups the user's groups hold, so that it cannot be reserved in the first place.

A restore has one more check, which holds for every role: while another user's reservation
in `PENDING`, `PENDING_PROVISION`, or `ACTIVE` holds the device, it is refused with 409
`Device has active reservations; restore blocked`, and with 503 when the reservations
service cannot answer. The caller's own reservation never blocks it.

The immediate apply (`POST /devices/{id}/config-versions/{vid}/apply`) is NOT widened
(issue #1092): it forwards the caller's token to execution `POST /execute`, which admits a
non-admin `configure` only with an explicit `manage` grant, so inventory asks for that same
grant up front and refuses everyone else with `403 manage grant required on this device for
an immediate apply (a reservation owner can schedule the apply instead)` before calling
execution. A reservation owner without a grant schedules the apply instead; the scheduler
fires it through execution's internal route under inventory's own authorization.

The two apply endpoints (`.../apply` and `.../schedule`) carry a second, narrower gate
after this authorization check (issue #839): a caller who passes manage-or-reservation
(manage alone for `.../apply`) still gets a `409 {"error": "driver_cannot_configure", ...}` if the device's driver
connection type has no `configure` in its contract (today, every type except
Management). The 409 always runs after the 403 check, never before, so an unauthorized
caller learns nothing about the device's driver. Config-version create/list/read/restore
are unaffected by this gate on every connection type; see `docs/DRIVERS.md` for the
full rule.

Execution carries an independent copy of the same contract check (issue #870):
`POST /execute` and `POST /execute/internal` refuse a `configure` action against a
connection type outside the same allowlist with the identical 409 `driver_cannot_configure`
shape, and refuse ANY action against a device with no resolvable driver with a 409
`device_has_no_driver`, both before any run row is created. This is the gate that
stops the AI commit path (`committer.py`), which posts `configure` straight to `/execute`
rather than going through either of inventory's apply endpoints above; the assistant's
`schedule_config_apply` tool uses inventory's schedule endpoint and meets inventory's gate.

Read paths (list config versions, get version detail, diff) are not gated by this
manage-or-reservation-ownership widening. As of issue #718, they instead carry the
same plain group-visibility gate as `GET /devices/{id}` and `GET /devices/{id}/ports`:
a non-admin caller outside the target device's groups gets 404, identical status and
detail to the device read, so a config-version read cannot be used to distinguish a
hidden device from one that does not exist. Admins are unfiltered. This is a narrower
boundary than the write widening above by design: a user can only book (and therefore
usefully read the configuration of) a device they can already see, so reservation
ownership adds nothing a read needs beyond visibility.

Three more reads originally shipped without this gate and were closed by issue #909:
`GET /device-groups/device/{id}` (device-group and user-group membership for a
device), `GET /devices/{id}/apply-jobs` (a device's config-apply job history), and
`GET /apply-jobs/{id}` (a single apply job, including driver-returned error text).
All three now call the same shared `check_device_read_visibility` helper
(`app/services/device_visibility.py`) the config-version reads use: a non-admin
caller outside the device's groups 404s, and the detail is each route's OWN existing
unknown-id phrasing, never a new one. `device-groups/device/{id}` keeps its
id-bearing detail (`Device {id} not found`, issue #392) for both the "does not exist"
and "exists but hidden" cases; the two apply-job routes keep their plain `Device not
found` / `Apply job not found`. `GET /apply-jobs/{id}` gates on the JOB's own
`device_id` (it takes no device_id path param), so a job whose device is hidden 404s
exactly like a job id that does not exist. Admins are unfiltered on all three, matching
every other read in this section.

A scheduled (`POST .../schedule`) apply job's authorization is not evaluated once and
forgotten: issue #704 re-checks the creator's authority at fire time, using the same
two grounds (explicit `manage` grant, or reservation-owner of an active reservation
containing the device) via ACL's and reservations' internal-token routes, since the
scheduler has no user JWT to re-forward. Auth is asked first whether the creator's
account is active, and a yes needs an active account. If the creator has no authority at fire
time (grant revoked, reservation ended, account not active), the job resolves `skipped` with the error
`creator no longer authorized for this device` rather than firing. When the question
cannot be answered at that moment (ACL, auth, or reservations is out), the job is not
fired and not refused: it stays `pending` and is asked about again at later ticks, and
ends `skipped` with `could not check in time whether the creator is authorized for this
device` only after `APPLY_JOB_CHECK_RETRY_SECONDS` (600 seconds by
default, issue #2254). This closes the gap
where a job scheduled far in advance could still fire once its creator no longer
qualifies. `scheduled_for` is also bounded (`apply_job_max_horizon_days`, default 30
days) so a job cannot sit queued indefinitely before this re-check ever runs, and a
caller-supplied `reservation_id` on the schedule request is validated up front (issue
#1104): it must name a reservation that is `ACTIVE` now and holds the device, and for a
non-admin one the caller owns. An admin is exempt from ownership only. Anything else is
422 (`reservation_id must reference an active reservation you own that includes this
device`; an admin sees `... an active reservation that includes this device`), and 503
`Could not verify the reservation; nothing was scheduled. Retry the request.` when the
reservations service cannot answer. Naming the reservation does not replace the
authorization check above: a non-admin still needs a `manage` grant or an active
reservation of the device, and the fire-time re-check still applies to an admin, who
has no standing of their own there, so an admin's job fires only while the admin holds
a grant or owns an active reservation of the device.

---

## Device Group Management (Admin Operations)

Device groups control which devices non-admin users can see and reserve. Each device
group contains a set of devices and a set of user group permissions. A user can see
a device if any of their user groups has permission on a device group containing that device.
Admins see all devices regardless of group assignments.

What a non-admin gets for a device follows from that, on every device read:

- `GET /api/inventory/devices` lists only visible devices, and of those only the devices
  under test (a device whose driver is a `Management` one): a visible switch is not listed.
- `GET /api/inventory/devices/{id}` and the port reads answer a hidden device exactly as an
  unknown one (404), and `POST /api/inventory/devices/batch` leaves a hidden id out. These
  three do answer a visible switch.
- The value of a `password` field is masked in all of them.
- When the auth service cannot answer the caller's groups, the read is refused with 503.

### List device groups

```
GET /api/inventory/device-groups
Authorization: Bearer <admin-token>
```

Returns a page of device groups with id, name, description, device_count, user_group_count.

### Get device group detail

```
GET /api/inventory/device-groups/{group_id}
Authorization: Bearer <admin-token>
```

Returns group info plus `devices` array and `user_groups` array.

### Create a device group

```
POST /api/inventory/device-groups
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "name": "Lab Pool A", "description": "Primary lab devices" }
```

Returns HTTP 201. Group names must be unique (409 on duplicate).

### Update a device group

```
PUT /api/inventory/device-groups/{group_id}
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "name": "Renamed Pool", "description": "Updated description" }
```

### Delete a device group

```
DELETE /api/inventory/device-groups/{group_id}
Authorization: Bearer <admin-token>
```

Returns HTTP 204. Device and permission associations are removed via cascade.

### Bulk add devices

```
POST /api/inventory/device-groups/{group_id}/devices/bulk
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "device_ids": ["uuid-1", "uuid-2"] }
```

Returns `{"added": 2, "skipped": 0}`. Skipped devices are already in the group. Every id
is checked first: when any id names no device, the request answers HTTP 422
`Devices not found: <sorted ids>` and adds nothing.

### Bulk remove devices

```
POST /api/inventory/device-groups/{group_id}/devices/bulk-remove
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "device_ids": ["uuid-1", "uuid-2"] }
```

Returns `{"removed": 1, "not_found": 1}`.

### Bulk add user group permissions

```
POST /api/inventory/device-groups/{group_id}/permissions/bulk
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "user_group_ids": ["uuid-1", "uuid-2"] }
```

Returns `{"added": 2, "skipped": 0}`.

### Bulk remove user group permissions

```
POST /api/inventory/device-groups/{group_id}/permissions/bulk-remove
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "user_group_ids": ["uuid-1"] }
```

Returns `{"removed": 1, "not_found": 0}`.

### Get visible devices for a user

```
GET /api/inventory/device-groups/visible-devices?user_id=<uuid>
Authorization: Bearer <any-authenticated-token>
```

Resolves the user's group memberships via the auth service, then returns
`{"device_ids": [...]}`: all device IDs accessible through device group permissions, plus
the instance devices the user's own live reservations hold (see "Instance devices of your
own reservation" below). The answer is by group membership whatever the named user's role,
so for an admin it is not the whole inventory, which an admin sees all the same.

This endpoint is self-service: a non-admin caller may only query its own `user_id`.
A request whose `user_id` does not match the caller's token returns 403. Admins and
superadmins may introspect any user's visible devices. This is the same rule the
acl permission-query endpoints enforce.

### Get the device groups of a device

```
GET /api/inventory/device-groups/device/{device_id}
Authorization: Bearer <any-authenticated-token>
```

The device groups a device is in, each with the user groups that hold a permission on it.
A non-admin gets it only for a device they can see; a hidden device answers the same 404 an
unknown id does.

### Default "No Pool" group

A device group named "No Pool" is automatically created on inventory service startup.
All new devices are auto-assigned to this group on creation.

### Instance devices of your own reservation

A dynamic instance is materialized as an inventory device (an instance device) that joins
"No Pool" like every device, a group a non-admin usually has no permission on. Visibility of
an instance device is also granted through the reservation that holds it (issue #1030): a
non-admin sees an instance device while one of their own `PENDING_PROVISION` or `ACTIVE`
reservations holds it, on each read that names the device (`GET /devices/{id}`,
`POST /devices/batch`, ports, device groups for a device, config versions, apply jobs) and in
the visible-devices answer, so the owner can open it and keep it in an edit of the
reservation's devices. The device list (`GET /devices`) still leaves it out for a non-admin,
since it answers them devices under test only. In the browser its page is reached from the
reservation: its name in the reservation's detail modal, on the Details and the Inventory
tab, is a link (issue #2582). Physical devices are never granted this way. Inventory asks reservations' internal
`GET /api/reservations/internal/held-devices` only when an instance device exists outside
the caller's group visibility; when that lookup cannot be answered the grant is skipped
(plain group visibility, logged as `instance_device_grant_unavailable`). Admins are
unfiltered as before, and their device list holds the instance.

---

## Template Management (Admin Operations)

Templates define the schema for devices and ports. Any authenticated user can list
and view templates, except that a non-admin sees a `dynamic` template only when it is
visible to them (issue #1053): its hypervisor names a device group (`device_group_id`)
and one of the caller's user groups holds a permission on that device group. A hidden
dynamic template is left out of the list (and its `total`) and answers
`GET /templates/{id}` with the same 404 `Template not found` as an unknown id, so a
reservation naming it is refused as not found too. A hypervisor with no device group
makes its templates admin-only. When auth cannot answer the group lookup the read fails
closed with 503. A non-admin read of `GET /templates` or `GET /templates/{id}` returns
`********` in place of a `password` field's non-empty `default`, the same masking a
non-admin device or port read applies to password values; admin, superadmin, and the
internal `GET /templates/{id}/internal` read return the default in clear. Creating,
updating, and deleting templates requires admin or superadmin role.

### List templates

```
GET /api/inventory/templates
Authorization: Bearer <any-authenticated-token>
```

Supports query param `template_type` to filter by "device", "port", or "dynamic".

### Get a template

```
GET /api/inventory/templates/{template_id}
Authorization: Bearer <any-authenticated-token>
```

### Create a template

```
POST /api/inventory/templates
Authorization: Bearer <admin-token>
Content-Type: application/json

{
  "name": "EX2300",
  "template_type": "device",
  "driver_id": "uuid-of-driver",
  "vendor": "Juniper Networks",
  "model": "EX2300",
  "part_number": "EX2300-48T",
  "icon": "firewall",
  "exclusive": true,
  "sections": [
    {
      "name": "Management",
      "fields": [
        { "key": "ip", "label": "IP Address", "type": "string", "required": true },
        { "key": "protocol", "label": "Protocol", "type": "dropdown", "options": ["SSH", "HTTPS"], "default": "HTTPS" }
      ]
    }
  ]
}
```

Returns HTTP 201. Template names must be unique (409 on duplicate).
Device templates require a `driver_id`; port templates must not have one.

### Update a template

```
PUT /api/inventory/templates/{template_id}
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "name": "EX2300 v2", "sections": [...] }
```

An update that names `driver_id` or `hypervisor_id` is checked against the same rules as
create: a device template keeps a non-Hypervisor driver and no hypervisor, and a dynamic
template keeps a Hypervisor recipe driver and a hypervisor. A violation answers HTTP 422
with the create path's message (for example `Device templates must have a driver`).

A dynamic template may also name a `port_template_id`, on create or in an update: the port
template the ports of its instances are made from (INV-TPL-36 in `docs/specs/inventory.md`).
Null, the default, means "Network card", a port template inventory stores at startup.
Anything but a template of type `port` is refused with 422, and so is the field on a device
or port template.

The driver of a device template cannot be changed to one of another type than `Layer 2
Switch` while a hypervisor names a device of the template as its switch (409).

The driver or the hypervisor of a dynamic template cannot be changed, and none of its
`password` fields removed, renamed, or retyped, while an instance device of it exists
(409). The driver and hypervisor changes also ask the execution service whether it still
tracks an instance of the template: 409 while it does, 503 when it cannot say.

### Delete a template

```
DELETE /api/inventory/templates/{template_id}
Authorization: Bearer <admin-token>
```

Returns HTTP 204. Blocked if devices or ports reference the template, or if a dynamic
template names it as its port template (409); "Network card" cannot be deleted. A dynamic
template is also blocked while the execution service still tracks an instance of it (409),
and when it cannot say (503).

---

## Driver Management (Admin Operations)

Driver packages are standalone entities that device templates reference via `driver_id`.
Any authenticated user can list, view, and download drivers. Uploading, updating,
and deleting drivers requires admin or superadmin role.

### List drivers

```
GET /api/inventory/drivers
Authorization: Bearer <any-authenticated-token>
```

### Get a driver

```
GET /api/inventory/drivers/{driver_id}
Authorization: Bearer <any-authenticated-token>
```

### Download a driver file

```
GET /api/inventory/drivers/{driver_id}/download
Authorization: Bearer <any-authenticated-token>
```

Returns the driver file as a binary download.

### Get a driver's config schema

```
GET /api/inventory/drivers/{driver_id}/config-schema
Authorization: Bearer <any-authenticated-token>
```

The schema a device configuration is checked against: the driver's own when it publishes
one, else HERD's built-in one for its connection type, named by `source` (`driver`,
`registry`, or `none`).

### Upload a new driver

```
POST /api/inventory/drivers
Authorization: Bearer <admin-token>
Content-Type: multipart/form-data

name: "Junos Management"
description: "Management driver for Juniper EX-series switches"
connection_type: "Management"
file: <upload .zip or .tar.gz, max 10 MB>
```

Returns HTTP 201. Driver names must be unique (409 on duplicate).
`connection_type` values: "Management", "Layer 1 Switch", "Layer 2 Switch", "Layer 3 Switch", "Hypervisor".

### Update driver metadata

```
PUT /api/inventory/drivers/{driver_id}
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "name": "Renamed Driver", "description": "Updated", "connection_type": "Management" }
```

A `connection_type` change is refused with HTTP 409 when it would break a template that
uses the driver: a change to `Hypervisor` while a device template uses it, or a change
away from `Hypervisor` while a dynamic template uses it.

### Replace driver file

```
PUT /api/inventory/drivers/{driver_id}/file
Authorization: Bearer <admin-token>
Content-Type: multipart/form-data

file: <upload .zip or .tar.gz, max 10 MB>
```

### Delete a driver

```
DELETE /api/inventory/drivers/{driver_id}
Authorization: Bearer <admin-token>
```

Returns HTTP 204. Blocked if templates reference the driver (409).

---

## Hypervisor Management (Admin Operations, ADR 0004)

Hypervisors back the dynamic-resources feature (issue #32): a `dynamic` template pairs
a registered hypervisor with a recipe driver package to materialize an instance per
reservation. Registering, updating, and deleting hypervisors requires admin or
superadmin role; there is no user-visible read surface (unlike templates and drivers,
which any authenticated user may list).

### List hypervisors

```
GET /api/inventory/hypervisors
Authorization: Bearer <admin-token>
```

### Get a hypervisor

```
GET /api/inventory/hypervisors/{hypervisor_id}
Authorization: Bearer <admin-token>
```

### Register a hypervisor

```
POST /api/inventory/hypervisors
Authorization: Bearer <admin-token>
Content-Type: application/json

{
  "name": "proxmox-lab-1",
  "description": "Primary Proxmox cluster",
  "endpoint": "https://proxmox.lab.internal:8006",
  "hypervisor_type": "proxmox",
  "secret_id": "uuid-of-secret",
  "enabled": true,
  "device_group_id": "uuid-of-device-group",
  "switch_device_id": "uuid-of-a-layer-2-switch-device"
}
```

Returns HTTP 201. Hypervisor names must be unique (409 on duplicate). `secret_id` must
reference an existing secret in the secrets service (422 if it does not; 503 if the
secrets service is unreachable). A secret a service manages, such as a webhook signing
key, is refused with 422 `Secret is managed by a service and cannot be used as a
hypervisor credential`, and an answer that does not say whether the secret is managed
is 503 (INV-HYP-17 in `docs/specs/inventory.md`). The credential itself is never
accepted inline.
`hypervisor_type` is a free string in v1 (e.g. `proxmox`, `vsphere`, `libvirt`).

`device_group_id` (optional, default null) decides who may see and book the dynamic
templates that use this hypervisor (issue #1053): the user groups with a permission on
that device group. Null means admins only. A device group that does not exist is refused
with 422 `Device group does not exist`; deleting the device group sets the field back to
null.

`switch_device_id` (optional, default null) names the device that stands for this
hypervisor in the wiring, its virtual bridge seen as a Layer 2 switch (issue #2653;
INV-HYP-18 to INV-HYP-20 in `docs/specs/inventory.md`). The device must exist and use a
driver of type `Layer 2 Switch` (422), and no other hypervisor may name it (409). While it is
named, the device cannot be deleted and its template and its driver keep that type (409).
No route uses it for a cable yet.

`enabled` (default true) is enforced (issue #1033): while it is false, a booking that
names a dynamic template of this hypervisor is refused with 422
`Hypervisor '<name>' is disabled; these dynamic templates cannot be booked until an admin
enables it: <template names>`, and the execution service refuses to create an instance
on it for a booking taken before it was disabled (logged as
`dynamic_instance_hypervisor_disabled`; that reservation fails by the provision timeout).
Instances that already exist are still torn down.

### Update a hypervisor

```
PUT /api/inventory/hypervisors/{hypervisor_id}
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "endpoint": "https://proxmox2.lab.internal:8006" }
```

Any combination of fields can be updated; omitted fields are unchanged. The resulting
secret is validated again against the secrets service, as on create, only when the update
actually changes `secret_id`, `endpoint`, or `hypervisor_type` (INV-HYP-5, INV-HYP-6); a
field sent with its stored value is not a change.
`"device_group_id": null` clears the device group (admins only from then on).
`"switch_device_id": null` clears the switch device. Clearing it, or naming another one in its
place, is refused with 409 while the execution service still tracks an instance on the
hypervisor, and with 503 when it cannot say; naming the first one is not.

### Delete a hypervisor

```
DELETE /api/inventory/hypervisors/{hypervisor_id}
Authorization: Bearer <admin-token>
```

Returns HTTP 204. Blocked (409) while any template still references the hypervisor, or
while the execution service still tracks an instance on it; 503 when it cannot say.

### Get a hypervisor (internal)

```
GET /api/inventory/hypervisors/{hypervisor_id}/internal
X-Internal-Token: <internal-api-token>
```

Service-to-service read used by the execution service's dynamic-resources create and
teardown flows to resolve a hypervisor's endpoint, type, secret reference, and switch
device.
Internal-token only.

### List hypervisors referencing a secret (internal)

```
GET /api/inventory/hypervisors/by-secret/{secret_id}/internal
X-Internal-Token: <internal-api-token>
```

Reverse lookup returning the id and name of every hypervisor that references the
given secret. Used by the secrets service's delete guard (issue #456), which refuses
with 409 `{"error": "secret_in_use", ...}` while any hypervisor still points at the
secret, and fails closed with 503 when inventory is unreachable. Internal-token only.

---

## Port Management (Admin Operations)

Ports are children of devices, typed by a port template. An authenticated user can view
the ports of a device they can see; the ports of a hidden device answer the same 404 an
unknown one does, and a non-admin reads the value of a `password` field masked. Creating,
updating, and deleting ports requires admin or superadmin role.

### List ports for a device

```
GET /api/inventory/devices/{device_id}/ports
Authorization: Bearer <any-authenticated-token>
```

### Create a port

```
POST /api/inventory/devices/{device_id}/ports
Authorization: Bearer <admin-token>
Content-Type: application/json

{
  "name": "eth0",
  "template_id": "uuid-of-port-template",
  "field_data": { "speed": "1Gbps" }
}
```

### Bulk create ports

```
POST /api/inventory/devices/{device_id}/ports/bulk
Authorization: Bearer <admin-token>
Content-Type: application/json

{
  "ports": [
    { "name": "eth0", "template_id": "uuid", "field_data": {} },
    { "name": "eth1", "template_id": "uuid", "field_data": {} }
  ]
}
```

### Get, update, delete a port

```
GET /api/inventory/ports/{port_id}
PUT /api/inventory/ports/{port_id}
DELETE /api/inventory/ports/{port_id}
Authorization: Bearer <admin-token> (PUT, DELETE) or <any-authenticated-token> (GET)
```

A port delete, and a PUT that changes the port's name, are refused with 409
`{"error": "port_cabled", "connection_count", "connection_ids"}` while any cabling
connection names the port (issue #1023): cabling records a cable's ports by name, so
the admin removes or re-records the cables first. The check fails closed with 503
`Could not verify port is not cabled` when cabling cannot answer. There is no force flag.

---

## Topology Persistence

Topology canvases (node positions, edges, metadata) are stored in the cabling service.
Any authenticated user can view and create saved topologies. Updating or deleting a
topology requires being its creator, or an admin or superadmin. A topology that a live
reservation still references cannot be deleted (see Delete a topology below).

### List topologies

```
GET /api/cabling/topologies
Authorization: Bearer <any-authenticated-token>
```

Query parameters (issue #958), all optional: `skip`, `limit` (1 to 500, default 50),
`search` (case-insensitive substring on the name, at most 255 characters, surrounding
whitespace ignored, blank means no filter), `owner` (`all` default, or `mine` for the
caller's own topologies, by the JWT `sub`), `sort_by` (`name`, `owner_name`,
`created_at`, `updated_at`; default `updated_at`), `sort_dir` (`asc`, `desc`; default
`desc`), and `id` (repeatable, at most 100: only these topologies). An unknown `owner`, `sort_by`, or `sort_dir` is a 422. `total` counts the
filtered set. Text fields sort case-insensitively in byte order with a missing owner
name treated as empty, the same on SQLite and Postgres, and every order ends with an id
tiebreak so pages never overlap. The filters only narrow the list: every role still
reads every topology.

### Get a topology

```
GET /api/cabling/topologies/{topology_id}
Authorization: Bearer <any-authenticated-token>
```

Decided 2026-09-13 (issue #763): this read stays open to every authenticated
role, canvas and all. Topologies are shared lab artifacts that users hand each
other to reserve and clone, and once validate and pathfind are visibility
filtered (below), a bare device id sitting in someone's canvas answers nothing
on its own: it cannot be turned into reachability, interface names, or subnets
without a route that now refuses to answer for gear the caller cannot see.

This is also safe with respect to device credentials (a later hardening pass):
a canvas device node's `data.device` is reduced to a fixed allowlist (id, name,
topology_type, connection_type, status, template_name, template_icon) on every
write, so the device's `field_data` (which can carry a clear-text password)
never enters a stored canvas in the first place, regardless of who reads this
route back.

### Validate a topology

```
POST /api/cabling/topologies/{topology_id}/validate
Authorization: Bearer <token>   # creator or admin
```

Returns the canvas's invalid edges and invalid routing intent for the topology
editor. Admin and superadmin callers are judged against the whole fleet. For a
non-admin caller the canvas is first filtered to the devices that caller can see
(the same device-group visibility that gates `GET /api/inventory/devices`): a
node naming a device outside it is reported through the existing
`missing_device` reason, exactly as a node whose device reference resolves to
nothing already is, and it is excluded from both the reachability pass and the
Layer 3 routing-intent pass, so no interface or subnet question is ever asked
about it. Issue #763: without that filter the route was a config-content oracle,
answering per arbitrary device id whether it is a Layer 3 switch, which
interfaces it has, and which subnets those interfaces carry. If the
device-visibility lookup cannot be answered, a non-admin's request fails closed
with a 503 and no partial result; admins never trigger the lookup. The
service-to-service `POST /validate/internal` (X-Internal-Token, no acting user)
is unfiltered and unchanged.

A consequence worth stating: a non-admin who somehow has a hidden device on
their canvas gets no routing-intent feedback for it. That is the intended
trade; authoring L3 intent on gear you cannot see is not a supported workflow.

`POST /api/cabling/topologies/import` (issue #908) applies the same
device-visibility filter for the same reason: import is open to any
authenticated user and, before this fix, resolved every device name and ran
this validator against the unredacted canvas regardless of caller, reopening
this route's own oracle through a batched side door (with `dry_run=true`
making it free of side effects). A non-admin's imported canvas name that
resolves to a device outside their visibility is now rejected with the same
`unresolved device names` reason a nonexistent name gets, and a raw device id
smuggled into the canvas with no name is redacted the same way this route
redacts one, so it can only ever surface as `missing_device`. See
[BULK_IMPORT_EXPORT.md](BULK_IMPORT_EXPORT.md#device-visibility-on-topology-import).

### Create a topology

```
POST /api/cabling/topologies
Authorization: Bearer <token>   # any authenticated user may create
Content-Type: application/json

{ "name": "Lab Topology A" }
```

Create takes `name` only and stores no canvas (`canvas_data` is null); set the canvas
with an update.

### Update a topology

```
PUT /api/cabling/topologies/{topology_id}
Authorization: Bearer <token>   # creator or admin
Content-Type: application/json

{ "name": "Updated Topology", "canvas_data": { "nodes": [...], "edges": [...] }, "description": "...", "expected_revision": 4 }
```

Every field is optional. The canvas field is `canvas_data`; an unknown field such as
`data` is ignored.

Issue #1813: every topology answer carries `revision`, the count of writes to the
topology. `expected_revision` names the revision the caller read, and the update is
written only while the stored topology still holds it; otherwise it is refused with
HTTP 409 `{"error": "topology_changed", "message": "...", "current_revision": N}` and
nothing is written. Read the topology again, or send the update again naming
`current_revision` to replace what is stored. A `canvas_data` sent without
`expected_revision` is accepted only while the topology has no stored canvas (a new
topology's first canvas); otherwise it is refused with HTTP 428
`{"error": "revision_required", "message": "..."}`. A rename sent without
`expected_revision` has no precondition. The check runs after the 404 and the 403.

A stored canvas that cannot be read makes `GET /api/cabling/topologies/{topology_id}`
answer HTTP 409 `{"detail": "Stored canvas cannot be read; save a new canvas to replace
it, or delete it", "current_revision": N}` instead of the topology, and a PUT that sends
no canvas answers the same. The owner repairs the topology with a PUT that sends a
canvas and names that `current_revision` as `expected_revision`, or deletes it. This
route answers three 409s, told apart by `detail`: the precondition's is an object with
`"error": "topology_changed"`, the canvas edit lock's (another user's live reservation
holds the topology, and the caller is not an admin) is an object with `message` and `reservations` and no `error` (each
entry `id`, `status`, `end_time`, `purpose`, and `owner_name` for a reservation the caller
may see, and `status` only for a holder they may not; issue #2153), and
the unreadable canvas's is a string.

### Delete a topology

```
DELETE /api/cabling/topologies/{topology_id}
Authorization: Bearer <token>   # creator or admin
```

Issue #977: the delete is refused with HTTP 409
`{"error": "topology_in_use", "reservation_ids": [...]}` (sorted) while any reservation
in a non-terminal status (`PENDING`, `PENDING_PROVISION`, `ACTIVE`) references the
topology, whoever holds it. `COMPLETED`, `CANCELLED`, and `FAILED` reservations do not
block: their forks are archived and self-contained. The check runs AFTER the 404 and the
403, so a caller who may not delete the topology learns nothing about its reservations.
It calls reservations' internal `/internal/by-topology/{topology_id}` lookup (every
reservation on the topology, all statuses, no pagination) and fails CLOSED: reservations
unreachable, a non-200, or a body not in the expected shape (including a status it does not
recognize) returns HTTP 503 ("Could not verify topology is not in use") and nothing is
deleted. There is no force flag and no cascade; cancel the reservations or let them end
first. The canvas edit lock on a reserved topology uses the same lookup but keeps failing
open. Known limit: a reservation created between the check and the delete's commit can
still reference a deleted topology.

### Clone a topology, and read or restore its versions

```
POST /api/cabling/topologies/{topology_id}/clone                          # any authenticated user
GET  /api/cabling/topologies/{topology_id}/versions                       # any authenticated user
GET  /api/cabling/topologies/{topology_id}/versions/{version_id}          # any authenticated user
GET  /api/cabling/topologies/{topology_id}/versions/diff?a=<id>&b=<id>    # any authenticated user
POST /api/cabling/topologies/{topology_id}/versions/{version_id}/restore  # creator or admin
Authorization: Bearer <token>
```

The clone belongs to the caller. A restore writes the live topology, so it is the
creator's or an admin's (403 otherwise), and it is refused with 409 `Topology has active
reservations; restore blocked` while any live reservation references the topology, the
caller's own included and for every role; like the edit lock it goes through when the
reservations service does not answer.

### Topology templates

```
GET    /api/cabling/templates                                  # any authenticated user
GET    /api/cabling/templates/{template_id}                    # any authenticated user
POST   /api/cabling/templates                                  # any authenticated user
POST   /api/cabling/templates/from-topology/{topology_id}      # any authenticated user
POST   /api/cabling/templates/{template_id}/instantiate        # any authenticated user
PUT    /api/cabling/templates/{template_id}                    # creator or admin
DELETE /api/cabling/templates/{template_id}                    # creator or admin
Authorization: Bearer <token>
```

A topology template is a canvas whose devices are replaced by roles. Everyone reads and
uses every template; only its creator, an admin, or a superadmin changes or deletes it
(403 otherwise). Template names are unique (409).

---

## Reservation Topology Fork (ADR 0006 P3a)

Each reservation gets an editable fork of its parent topology on activation, so
live edits stay off the shared master template. The reservations service exposes
five user-facing fork endpoints (they forward to the cabling service's internal
fork surface). All five are owner-or-admin gated: the reservation owner, an
admin, or a superadmin.

Read the fork (allowed for any reservation status, so the as-built record stays
readable after the reservation ends; on an ACTIVE reservation with no fork yet it
lazy-creates one):

```
GET /api/reservations/{reservation_id}/fork
Authorization: Bearer <token>   # owner or admin
```

The fork's `connections` (its resolved wiring) are redacted to the caller's device
visibility (issue #1008), the same way pathfind redacts a hidden transit hop: for a
non-admin owner, each end on a device they cannot see comes back with its device id
and port `null`, the row's `physical_connection_id` `null`, and `hidden: true`.
Admins see every value. If visibility cannot be verified the read is a 503 and
nothing is returned.

Loosely edit the fork canvas (stored as a draft with no reconcile) and commit a
reconcile that appends a fork version. Both mutations require the reservation to
be `ACTIVE`; a fork is editable only while its reservation is live, and either
returns `409` otherwise. A save chooses each link's path around the ports other active
reservations hold, and a save for which every path is held returns `409` with the
conflicting ports and the blocking reservation. Each conflict also carries the holder's
`purpose`, `owner_name`, `start_time`, and `end_time` when the caller may see that
reservation under the calendar's rule (an admin sees every holder; a non-admin sees their
own, or a holder all of whose devices are visible to them), and none of the four otherwise. Since
the 2026-09-04 fork endpoint-membership fix, a save (or the activation snapshot)
naming a canvas endpoint device outside the reservation's own device set also
returns `409` (`fork_device_not_member`, naming the offending device ids);
admins are not exempt, and PATCH-add is the way to bring a device into the
reservation first. Issue #701 phase 2 pushes the same check earlier: creating
a reservation with a `topology_id` whose canvas names a device outside
`device_ids` is refused at `422` (`topology_device_not_member`, naming the
offending device ids) before any row is written, and a PATCH that edits
`device_ids` on a topology-bound reservation re-runs the same check (`400`,
same detail shape) while the reservation has no fork yet, so the mismatch never
has to wait for the first fork write to surface. Once an `ACTIVE` reservation has
its fork, the fork judges the edit and a device the topology draws may be removed
(issue #2240).

```
PUT  /api/reservations/{reservation_id}/fork/canvas    # owner or admin, ACTIVE only
POST /api/reservations/{reservation_id}/fork/save       # owner or admin, ACTIVE only
Authorization: Bearer <token>
```

When the reservation ends the fork is archived to an immutable as-built record:
the read endpoint still returns it, but the two mutations are refused.

Read one past fork version's full canvas payload (any reservation status, the
same visibility rule as the fork GET), and restore the fork's draft to a past
version (`ACTIVE`-only, `409 {"error": "reservation_not_active"}` otherwise). Restore
touches only the draft `canvas_data`; it appends no fork version of its own and
wires nothing until the next save (issue #622):

```
GET  /api/reservations/{reservation_id}/fork/versions/{version_id}          # owner or admin, any status
POST /api/reservations/{reservation_id}/fork/versions/{version_id}/restore  # owner or admin, ACTIVE only
Authorization: Bearer <token>
```

A draft, a save, and a restore may carry `write_order` (`session_id` and `number`), which
orders the canvases of one editing session: a number lower than one already stored from that
session is refused with `409 fork_canvas_superseded` and changes nothing. A write the server
could not commit in its time is a `503` `fork_write_expired`, and that write is not stored
(issue #2425; TOPO-ORDER-1, TOPO-ORDER-2). A save that three edits of the
reservation's devices in a row outran is a `503` `fork_device_set_changed`, and is not stored
either (RES-FORK-28).

Read the reservation's per-connection wiring status, and reattempt its
hardware-retryable FAILED rows. After a fork save reconciles the intended
wiring, the execution service applies each row connection-by-connection and
records the applied state; these owner-or-admin gated endpoints proxy that
per-connection state (ADR 0007). Since ADR 0009 phase 8 the relayed rows span
all three layers, each tagged `layer`: L1 cross-connects, L2 VLAN memberships,
and L3 route pins, and the retry outcomes are tagged the same way. The status
read is allowed for any reservation status, so the applied and FAILED rows stay
readable after the reservation ends. Retry is permitted for `ACTIVE` and the
terminal statuses `COMPLETED`/`CANCELLED`/`FAILED`, and returns `409` only for
`PENDING`/`PENDING_PROVISION` (there is no provisioned wiring to reattempt yet).
On an ended reservation the freeze is direction-scoped (ADR 0009 phase 3): a
build is still refused (execution reports it `frozen` or relays its own `409`),
while a stuck release-direction disconnect may finish. A row the background
retry channel is already driving is reported `in_progress` and left alone
(issue #817), so a retry never doubles a driver call:

```
GET  /api/reservations/{reservation_id}/wiring-status   # owner or admin, any status
POST /api/reservations/{reservation_id}/wiring/retry    # owner or admin; not PENDING/PENDING_PROVISION
Authorization: Bearer <token>
```

---

## Reservation Calendar

The calendar provides a cross-user view of reservations within a time range.
Available to all authenticated users.

```
GET /api/reservations/calendar?range_start=2026-01-01T00:00:00&range_end=2026-02-01T00:00:00
Authorization: Bearer <any-authenticated-token>
```

Supports query params: `range_start` (required), `range_end` (required),
`status` (list, optional), `device_id` (optional). Non-admin users see only
reservations whose devices are all visible through their device group permissions.
When that visibility cannot be verified (inventory unreachable, a non-200, or a
malformed answer), a non-admin's calendar fails closed: 503 with the detail
`Could not verify device visibility; reservations were not returned. Retry the request.`
and no rows (issue #1000). Admins are unfiltered and are never refused for this.

---

## Device Availability over a Window

Before booking, any authenticated user can ask whether devices are free over a window
and, for each busy one, when it is free again (issue #1939). A device answered busy is
one a booking's time-conflict check would refuse for that window. It is not a
booking's only check: a start-now booking of a device that is not `AVAILABLE` is
refused before it, so a free answer does not promise the booking succeeds. A window
longer than `RESERVATION_MAX_DURATION_SECONDS` is refused with 422, as on create: the
cap bounds the cost of the read, which looks that far past each side of the window.
It does not bound every window a booking is judged over. Adding a device to an
existing reservation judges its whole remaining window without the cap, so for a
reservation booked under a larger cap, previewing that edit here gets the 422 while
the edit itself is answered. When a device's bookings run on to the end of what was
read, `free_at_is_lower_bound` is true and the device may stay held after `free_at`;
when it is false, `free_at` is exact.

```
POST /api/reservations/availability
Authorization: Bearer <any-authenticated-token>
{"device_ids": ["<id>", ...], "start_time": "...", "end_time": "...", "exclude_reservation_id": null}
```

A non-admin must be able to see every named device: an id outside their device group
visibility, or one no device has, is 403 `You do not have access to one or more
requested devices`, and when visibility cannot be verified the request fails closed
with 503 and no device facts. `exclude_reservation_id` must be the caller's own
reservation (any reservation for an admin), else 404 `Reservation not found`. Only an
admin's answer names the reservations that hold a busy span (`reservation_ids`); a
non-admin's names no reservation, user, owner, or purpose. A booking refused for a
time conflict (409) carries the same per-device facts as `conflicts`, beside the
unchanged `detail` sentence, with no holder named for anyone. A non-admin's
entry has those facts when their own read of inventory answered the device, and is the
device's id alone otherwise.

The web UI asks this before saving in the create dialog, the Edit devices dialog, the
end-time edit, and the AI commit dialog, and shows each busy device with when it is
free again and never who holds it, for admins too; a check that fails never blocks the
save.

---

## Lab Purpose Classification (ADR 0013, issue #646)

The configured taxonomy, open to any authenticated user:

```
GET /api/reservations/purpose-categories
Authorization: Bearer <token>
```

Set or clear a reservation's purpose category, owner-or-admin gated, allowed
in any status including terminal ones so past reservations can be classified
retroactively:

```
PATCH /api/reservations/{reservation_id}/purpose-category
Authorization: Bearer <token>   # owner or admin
```

A user who is neither gets 403 `Only the reservation owner or an admin may set its purpose
category`.

Phase 2's AI suggestions wait for an admin on the Purpose Review page
(`/admin/purpose-review`) rather than applying automatically. All five
endpoints below are admin-only:

```
GET  /api/reservations/admin/purpose-review                       # paginated review queue
POST /api/reservations/admin/purpose-review/{reservation_id}/accept    # accept the suggestion or a chosen override
POST /api/reservations/admin/purpose-review/{reservation_id}/dismiss   # decline, keeps the suggestion for metrics
POST /api/reservations/admin/purpose-review/{reservation_id}/classify  # classify this one reservation now (issue #808)
POST /api/reservations/admin/purpose/backfill                     # mark eligible reservations for the classify sweep
Authorization: Bearer <token>   # admin or superadmin
```

See [AI_PURPOSE_CLASSIFICATION.md](AI_PURPOSE_CLASSIFICATION.md) for the
ai-orchestrator endpoints (`POST /api/ai/classify-purpose/preview`,
`POST /api/ai/internal/classify-purpose`) that produce the suggestions this
page reviews.

---

## AI Service

```
GET  /api/ai/status                                    # open
GET  /api/ai/quota                                     # any authenticated user, own usage
POST /api/ai/generate                                  # any authenticated user
POST /api/ai/commit                                    # any authenticated user
POST /api/ai/reservations/{id}/assistant               # reservation owner
POST /api/ai/reservations/{id}/assistant/stream        # reservation owner
POST /api/ai/classify-purpose/preview                  # any authenticated user
POST /api/ai/templates/suggest-identity                # admin or superadmin
GET  /api/ai/usage                                     # admin or superadmin
POST /api/ai/recipes/draft                             # admin or superadmin
GET  /api/ai/recipes/draft/{draft_id}                  # admin or superadmin
POST /api/ai/recipes/draft/{draft_id}/refine           # admin or superadmin
POST /api/ai/admin/plans                               # admin or superadmin
POST /api/ai/admin/plans/table/columns                 # admin or superadmin
POST /api/ai/admin/plans/table                         # admin or superadmin
POST /api/ai/admin/plans/template/proposal             # admin or superadmin
POST /api/ai/admin/plans/template                      # admin or superadmin
GET  /api/ai/admin/plans                               # admin or superadmin, own and confirmed plans
GET  /api/ai/admin/plans/{plan_id}                     # admin or superadmin, own or confirmed plan
POST /api/ai/admin/plans/{plan_id}/devices             # the admin who made the plan
POST /api/ai/admin/plans/{plan_id}/refine              # the admin who made the plan
POST /api/ai/admin/plans/{plan_id}/confirm             # the admin who made the plan
POST /api/ai/admin/plans/{plan_id}/again               # the admin who made the plan
```

For a proposal, a commit, and a conversation the AI service has no right of its own: it
reads and writes the other services with the caller's token, so a proposal names only what
the caller can see and a commit is judged as the caller's own booking. A device configuration in a commit is pushed through
`POST /api/execution/execute`, so a user who holds no `manage` grant on the device gets
that device's push refused; the topology and the reservation stay.

A plan of devices is written through inventory's own import with the token of the admin who
confirms it, so inventory judges the role again and records that admin as the devices' creator.

A conversation with the assistant belongs to the reservation's owner, for every role: it
opens with a read of the reservation that answers only its owner, so an admin gets 404 on
another user's reservation, and a conversation id that is not the caller's own is 404 too.

The recipe routes answer 403 unless `AI_RECIPE_AUTHORING_ENABLED` is on, for admins too, the
plan routes unless `AI_ADMIN_ASSISTANT_ENABLED` is on, and the classification routes answer 403 unless `AI_PURPOSE_CLASSIFICATION_ENABLED` is on.
Every route that calls the model answers 503 while no provider is configured, and 429 once
the caller's daily token quota (`AI_DAILY_TOKEN_QUOTA`, when one is set) is spent.

---

## Configuration service

```
GET  /api/config/status            # open
GET  /api/config/schema            # open
POST /api/config/login             # open; the configuration password
POST /api/config/change-password   # configuration session
GET  /api/config/settings          # configuration session
GET  /api/config/apply/last        # configuration session
PUT  /api/config/settings          # configuration session, password changed
POST /api/config/apply             # configuration session, password changed
```

The configuration page does not use HERD accounts. It has one password, taken from
`CONFIG_ADMIN_PASSWORD` or generated and logged on its first use, and a login with it answers a
session token good for 30 minutes, or until the password changes, on these routes only. A HERD access token does not open
them, a superadmin's included, and a configuration session opens nothing else. While the
password is still a generated one, saving settings and applying them answer 403 until it is
changed. Whoever holds the password can change the sign-in method and every other setting
on that page, so treat it as you treat the superadmin's.

---

## Provision-Result Callback (Internal, ADR 0004)

```
POST /api/reservations/internal/{reservation_id}/provision-result
X-Internal-Token: <internal-api-token>
Content-Type: application/json

{ "succeeded": true, "device_ids": ["uuid-of-materialized-device"], "error": null }
```

Reported by the execution service once it has resolved every dynamic instance a
reservation booked. Guarded by `X-Internal-Token`; idempotent per reservation, so a
duplicate or late callback (one arriving after the timeout backstop already failed the
reservation, or a user cancelled it) is a no-op that returns 200 with `applied: false`
rather than resurrecting or re-transitioning the row. On success, the materialized
device ids are attached to the reservation and it activates (staging
`reservation.created` so physical L1/L2/L3 provisioning and the topology fork proceed);
on failure it lands `FAILED` and stages `reservation.failed`, which drives the
execution-side dynamic-instance teardown. See [ARCHITECTURE.md](ARCHITECTURE.md#dynamic-resources-hypervisor-backed-templates-adr-0004-issue-32).

---

## Execution Service (Admin / Internal Operations)

The execution service runs driver code on infrastructure devices. Admins can view
execution runs, manually trigger driver actions, and retry failed runs. The device
check endpoint is for internal service-to-service use only.

### List execution runs

```
GET /api/execution/runs
Authorization: Bearer <token>
```

Supports query params: `device_id`, `reservation_id`, `status`, `created_after`,
`created_before` (ISO 8601 timestamps bounding the run's creation time), `initiator`
and `exclude_initiator` (each repeatable; what started the run, one of `user`,
`api_token`, `scheduled_apply`, `retry`, `health_poll`, `device_check`, `wiring`,
`dynamic_instance`, `unknown`; any other value is 422), `skip`, and `limit` (default
50, at most 500).

The web UI has no page for this list, for the run detail, or for the manual execute, the
run retry, and the re-drive and settle below; they are API only.

Auth: admin or superadmin can list with any combination of filters (including
the unscoped form with no `reservation_id`). Non-admin callers must supply a
`reservation_id` they own; the execution service verifies ownership via a
cross-service `GET` to the reservations service with the caller's JWT. A
non-admin request without `reservation_id`, or with a `reservation_id` the
caller does not own, returns 403. A non-admin's list then holds only the runs
on devices the caller can see under device-group visibility, which execution
asks inventory once per request with the caller's JWT; a run on any other device
(a transit switch the wiring touched, for example) is not listed, and a lookup
inventory cannot answer is 503 with no rows. Admins are not filtered. This is
used by the AI reservation assistant's `list_executions_for_reservation` tool so
reservation owners can inspect their own apply history without being granted
admin.

### Read a run's command transcript

```
GET /api/execution/runs/{run_id}/commands
Authorization: Bearer <token>
```

Admins may read any run's transcript. A non-admin may read the transcript of a
run tied to a reservation they own (403 otherwise; a run with no reservation is
admin only) on a device they can see; a run on a device outside their visibility
answers exactly as an unknown run id (404 `Execution run not found`), and a
visibility lookup inventory cannot answer is 503.

### Get execution run detail

```
GET /api/execution/runs/{run_id}
Authorization: Bearer <admin-token>
```

### Manually execute a driver action

```
POST /api/execution/execute
Authorization: Bearer <admin-token>
Content-Type: application/json

{
  "device_id": "uuid-of-device",
  "action": "status",
  "user_id": "uuid-of-user",
  "reservation_id": null,
  "port_a": null,
  "port_b": null
}
```

Returns HTTP 201 with the execution run result. `user_id` is required by the body and not
used: the run is recorded under the caller.

Admins may execute any action. A non-admin may call this endpoint only when the action is `configure` and the caller holds an ACL `manage` grant on the target device; any other non-admin call is rejected 403 (`Admin access required`, or `Admin access or device manage grant required` when the grant is missing).

A `reservation_id`, when given, must name a reservation that holds the device and, for a non-admin, one the caller owns (admins are exempt from ownership, not from the device check); otherwise the call is refused with 422 before any run row or driver call, and with 503 when the reservations service cannot answer. The run row's reservation is therefore always one that held the device.

The body also takes `method_kwargs`, `dry_run` (default false), and an optional `config_version_id`: the config version the arguments came from. Inventory's two apply paths send it, the run records it, and a retry of a run whose stored arguments were masked reads the configuration back from it (see Retry below). It is recorded, not checked, at execute time.

A port action (`connect_ports`, `disconnect_ports`, `add_to_vlan`, `remove_from_vlan`) that names a protected port, an end of a connection cabling marks shared (ADR 0019), is refused with 409 `port_protected` before any run row is written or driver loaded, for admins too; names are compared without regard to case or surrounding spaces. On a device with a protected port, arguments that name a port other than as a string under `port`, `port_a`, or `port_b`, or that carry another key beside `vlan_id` and `tag`, are refused with 422. When cabling cannot answer which ports are protected, the call is refused with 503. A retry of a failed run is judged the same way.

### Retry a failed run

```
POST /api/execution/runs/{run_id}/retry
Authorization: Bearer <admin-token>
```

Only runs with status FAILED or TIMEOUT can be retried. A retry repeats the original run's mode: a dry run is retried as a dry run. A run that does not record whether it was a dry run (one created before that record existed) is refused with 409. A run stores its keyword arguments masked; when masking changed them, the retry reads the configuration back from the run's config version with the admin's token and refuses with 409 when the run names none or the version no longer matches (503 when inventory cannot answer). An `add_to_vlan` run of a reservation's wiring is refused with 409: **Retry failed** on the reservation's Wiring tab retries that join.

### Re-drive pinned release wiring rows

```
POST /api/execution/reservations/{reservation_id}/wiring/redrive-pinned-releases
Authorization: Bearer <admin-token>
```

For a reservation that has ended (its wiring frozen), drives once each FAILED release row (a disconnect, a VLAN leave, or a route removal) whose reason pins a broken driver package, a missing template of the row's own switch, or a switch whose stored field data inventory withheld in part, rows no retry channel drives (issue #1199). Answers 200 with `{reservation_id, results}`, each result carrying the row's identity and an `outcome` of `released`, `superseded`, `still_failed`, or `in_progress`, and an empty list when no row qualifies; 409 when the reservation's wiring is not frozen; 503 when an inventory read fails; 401 without a token and 403 for a user. Two calls at once never drive one row twice: the second reports it `in_progress`.

### Settle a wiring row by hand

```
POST /api/execution/reservations/{reservation_id}/wiring/{layer}/{row_id}/settle
Authorization: Bearer <admin-token>
Content-Type: application/json

{
  "reason": "port 0/0/1 is out of VLAN 300, checked on the console",
  "settle_token": "<the row's settle_token from GET /api/reservations/{id}/wiring-status>"
}
```

For a reservation that has ended, marks one FAILED row (`layer` is `l1`, `l2`, or `l3`) RELEASED with the reason and the admin's user id, which the reservation's owner can read (issues #2177 and #2191). HERD drives no removal for the row: check the switch first. On L2 every VLAN allocation of the reservation that no row names is then released, the row's own included. Answers 200 with `outcome` `settled`, or `already_settled` for a row this call settled before, on which it only runs the allocation check again; 404 for a row that is not the reservation's on that layer; 409 when the reservation has not ended, or the row is ACTIVE, was RELEASED by anything else, is being driven, or changed since it was read; 401 without a token and 403 for a user. The steps are in [OPERATIONS.md](OPERATIONS.md), "Settling a wiring row by hand".

### Trigger device status check (internal)

```
POST /api/execution/device-check
X-Internal-Token: <internal-api-token>
Content-Type: application/json

{
  "device_id": "uuid-of-device",
  "user_id": "uuid-of-requesting-user"
}
```

Runs `login`, then `status`, then `logout` on the device and answers the status
run's id and output with a verdict: the status run's own status and error, or
`FAILED` with `device reported unreachable` when that run ended `SUCCESS` but its
answer says the device is unreachable. A failed `login` ends the check there: the answer
is `FAILED` with the login run's id and error. It is an API surface for operators and
callers holding the internal token; no HERD service calls it today, and the
scheduled health poll runs the same sequence itself without going through it.

### Get device health snapshot

```
GET /api/execution/device-health/{device_id}
Authorization: Bearer <token>
```

Returns the periodic-poll snapshot for a device: `last_polled_at`, `last_status`
(UNKNOWN, HEALTHY, DEGRADED, UNREACHABLE), `last_run_id`, `consecutive_failures`,
`next_poll_at`. Available to any authenticated user; a non-admin gets a device's
real snapshot only when the device is inside their device-group visibility (which
execution asks inventory with the caller's JWT), and any other device answers
exactly as an unpolled one (below), so the answer does not reveal whether a hidden
device exists. A visibility lookup inventory cannot answer is 503.

On miss (device has not been polled yet), returns a synthesized 200 with
`last_status=UNKNOWN`, `consecutive_failures` 0, and the other fields null. This is deliberate: the frontend
renders a health badge on every device-detail page and per-device 404 handling
would be noisy.

### List device health snapshots

```
GET /api/execution/device-health
Authorization: Bearer <admin-token>
```

Supports query params: `skip`, `limit`, optional `last_status` filter. Admin or
superadmin only.

### Health-poll registry (internal)

```
GET /api/inventory/devices/health-config
X-Internal-Token: <internal-api-token>
```

Returns the resolved `poll_interval_seconds` per device for the execution
service's health-poll scheduler to refresh from. Internal-token only.

### Latest device config version (internal)

```
GET /api/inventory/devices/{device_id}/config-versions/latest/internal
X-Internal-Token: <internal-api-token>
```

Returns the device's newest config version (highest `version_number`) with its
full config payload. Used by the execution service's NATS consumer to read the
`routes` array of a Layer 3 switch at reservation provisioning time; the
consumer has no acting user, so it cannot use the JWT-gated config-version
endpoints. Returns 404 when the device is unknown or has no config versions.
Internal-token only.

### List admin user-ids (internal)

```
GET /api/auth/internal/admins
X-Internal-Token: <internal-api-token>
```

Returns user-ids for users with role admin or superadmin (active accounts only).
Used by the notifications service to fan out `device.health_transition` events
to all admins, and by reservations to learn whether a reservation's owner is an
admin when another admin adds devices to it (RES-PATCH-7). Internal-token only.

### Get a user's groups (internal)

```
GET /api/auth/internal/users/{user_id}/groups
X-Internal-Token: <internal-api-token>
```

Same response shape as `GET /groups/user/{id}`, for a caller with no user JWT to
forward. Used by ACL's `POST /internal/check` (issue #704) to resolve group
membership for inventory's apply-job fire-time authority re-check, and by inventory for
the same re-check, to learn whether the job creator's account is active. Scoped to active
users only, unlike `/internal/users/{id}/contact` above: 404 for an unknown OR a
deactivated user, since an authority re-check must never resolve group membership
for an account that has since been disabled. Internal-token only.

### List active reservation users for a device (internal)

```
GET /api/reservations/internal/active-users?device_id=<uuid>
X-Internal-Token: <internal-api-token>
```

Returns deduped user-ids of every user with an ACTIVE reservation that includes
the given device. Used by the notifications service to fan out
`device.health_transition` events to anyone currently using the device.
Internal-token only.

### List the devices a user's live reservations hold (internal)

```
GET /api/reservations/internal/held-devices?user_id=<uuid>
X-Internal-Token: <internal-api-token>
```

Returns `{"device_ids": [...]}`, every device of the user's `PENDING_PROVISION` and
`ACTIVE` reservations, deduplicated and sorted. Used by inventory to grant a non-admin
owner visibility of their own instance device (issue #1030); inventory intersects the
answer with instance devices, so physical devices gain nothing from it. Internal-token
only (403 `Invalid internal token` otherwise).

### Read what names a reservation (internal)

```
POST /api/reservations/internal/names
X-Internal-Token: <internal-api-token>

{"reservation_ids": ["<uuid>", ...]}
```

Takes 1 to 100 ids and returns a list of `{id, user_id, owner_name, purpose, device_ids}`,
one for each id that names a reservation, whoever owns it and whatever its status; the
purpose is one line of at most 120 characters, or null (issue #2153). Used by
notifications to name a reservation to its owner, by inventory in the device delete and
configuration restore refusals, and by cabling in the topology restore and save refusals. The
answer is not filtered by anyone's visibility: each of them shows a purpose or an owner
only to the reservation's owner, an admin, or a user who may see every device of it.
Internal-token only (403 `Invalid internal token` otherwise).

---

## Inventory Management (Admin Operations)

Admin and superadmin endpoints for the inventory service all require a valid
`admin` or `superadmin` JWT.

### Add a device

```
POST /api/inventory/devices
Authorization: Bearer <admin-token>
Content-Type: application/json

{
  "name": "FW-LAB-01",
  "template_id": "uuid-of-device-template",
  "topology_type": "PHYSICAL",
  "field_data": { "ip": "10.0.0.1", "login": "admin", "password": "secret" }
}
```

Devices are typed by a device template (template_type must be "device"). Field data
is validated against the template's section definitions (required fields, type checks,
dropdown values). Device names must be unique (409 on duplicate).

`topology_type` values: `PHYSICAL`, `CLOUD`
`status` values: `AVAILABLE`, `RESERVED`, `OFFLINE`, `MAINTENANCE`

### Update a device

```
PUT /api/inventory/devices/{device_id}
Authorization: Bearer <admin-token>
Content-Type: application/json

{ "name": "FW-LAB-01-updated", "field_data": { "ip": "10.0.0.2", "login": "admin", "password": "new-secret" } }
```

Any combination of fields can be updated. Omitted fields are unchanged.
Field data is re-validated against the template on update.

### Remove a device

```
DELETE /api/inventory/devices/{device_id}
Authorization: Bearer <admin-token>
```

Returns HTTP 204 on success. Issue #391: refused with HTTP 409 when the device is held
by a reservation in a non-terminal status (`PENDING`, `PENDING_PROVISION`, `ACTIVE`), so
the delete cannot orphan the device UUID in reservations, cabling, and execution (no
cross-schema foreign keys by design). Issue #900 extends the refusal to a device that is
only a transit hop on a live reservation's saved fork wiring (for example a switch
between two booked devices), which no reservation books as a member. The 409 detail is
`{"error": "device_in_use", "reservation_ids": [...], "transit_reservation_ids": [...], "transit_reservations": [...]}`:
`reservation_ids` is the sorted union of both causes, and `transit_reservation_ids` is
the sorted subset that holds the device only as a transit hop (always present, empty when
none), and `transit_reservations` gives each of those its `purpose` and `owner_name`
beside its `id` (issue #2153; only an admin deletes a device, and an admin may see every
reservation). The check calls reservations' internal `/internal/by-device/{device_id}` lookup and
cabling's internal `GET /internal/forks/by-device/{device_id}` (non-archived forks whose
`fork_connections` name the device on either end of any hop) and fails CLOSED: either
service unreachable, erroring, or answering with an unparseable body returns HTTP 503
("Could not verify device is not in use") rather than silently letting the delete through. There is no force flag; cancel or
let the blocking reservation end first. Issue #940 adds a second refusal, checked AFTER
the one above (so `device_in_use` wins when both apply): a device that any cabling
connection still names, on either end, is refused with HTTP 409
`{"error": "device_cabled", "connection_count": N, "connection_ids": [...]}`.
`connection_count` is the true total and `connection_ids` a sorted sample capped at 10.
It comes from the same cabling response as the fork check (the route also answers
`connection_count` and `connection_ids`), so there is still one cabling call; a cabling
build that does not return those keys reads as the same 503, never as "not cabled".
Remove the device's connections (Administration, Connections) first; there is no cascade
and no force flag. Known limit: a fork is archived when its
reservation goes terminal, while execution's hardware teardown runs asynchronously
afterwards, so a delete in the short window just after a cancel can still precede the
release of the device's cross-connects. The internal dynamic-instance delete
(`DELETE /devices/{id}/internal`) is exempt, as before.

### Batch device identity and type (internal, ADR 0014)

```
POST /api/inventory/internal/devices/batch
X-Internal-Token: <internal-api-token>
Content-Type: application/json

{ "device_ids": ["uuid-1", "uuid-2"] }
```

For callers with no acting user to forward: cabling's Layer 3 routing-intent validation pass
(issue #34), which needs each L3-carrying switch node's `connection_type`; cabling's reads of
the names and types of the devices at the ends of a cable, and of the names a topology
export writes; execution's names of the switches
in a wiring status; and execution's health scheduler, which reads the poll interval of a
device its list does not have yet. Deliberately thinner than the public `/devices/batch`: only
id, name, connection_type, status, and `resolved_poll_interval_seconds`, no field_data,
driver, or template detail.
Unknown ids are omitted from the response rather than erroring.

### Materialize a dynamic instance (internal, ADR 0004)

```
POST /api/inventory/devices/internal
X-Internal-Token: <internal-api-token>
Content-Type: application/json

{
  "template_id": "uuid-of-dynamic-template",
  "reservation_id": "uuid-of-reservation",
  "name": null,
  "field_data": { "image": "ubuntu-24.04", "cpu": 2, "memory_mb": 4096 },
  "request_id": "uuid-of-the-dynamic-request",
  "ports": [{ "name": "net1" }, { "name": "net2" }]
}
```

Used by the execution service after a dynamic-resources recipe's `create_instance`
succeeds; not reachable with an admin JWT. Accepts only a `dynamic` template (422
otherwise). The created device is `RESERVED` and joined to the "No Pool" device group
like every device; when `name` is omitted, one is generated as
`<template-name>-<first-8-chars-of-reservation-id>-<n>`. `field_data` is validated
against the template's fields but tolerates unknown keys, since the recipe's
`create_instance` result carries instance attributes (e.g. a management address) that
are not template fields. Returns HTTP 201.

`ports` (optional; absent, null, and an empty list are the same) are the network cards the
recipe reported, at most 16, each with a name of its own (422 otherwise). They are stored
with the device, both or neither, and are ordinary ports for every reader. Nobody adds,
renames, or deletes a port of such a device afterwards: the admin port routes answer 409. A
create whose `request_id` already has a device returns that device and adds no port to it;
the answer's `port_count` says how many it has. The execution service does not send `ports`
yet.

### Delete a dynamic instance (internal, ADR 0004)

```
DELETE /api/inventory/devices/{device_id}/internal
X-Internal-Token: <internal-api-token>
```

Used by the execution service after a dynamic-resources recipe's `destroy_instance`
succeeds. The device's ports go with it; cabling is not asked. Returns HTTP 204; 404 if the
device is absent; 409 if the device exists but
is not a dynamic instance, since this surface only manages dynamic instances (physical
devices stay admin-managed through the endpoints above).

---

## Backend Connection Management (Admin Operations)

Backend connections are physical cables or virtual links between device ports.
They are managed by administrators. A user reads the ones with an end on a device they can
see, on the topology canvas and on a device's ports, but cannot create, change, or delete
them.

### List connections

```
GET /api/cabling/connections
Authorization: Bearer <any-authenticated-token>
```

Admin and superadmin callers see every connection in the fleet, unfiltered. A
non-admin caller is restricted to connections where at least one endpoint device is
visible to them (the same device-group visibility that gates `GET /api/inventory/devices`);
a connection between two devices the caller cannot see is omitted entirely, and
`total` reflects the filtered count. This closes a reconnaissance path that fed the
fork-membership finding (issue #701): before this filter, any authenticated user could
enumerate device ids and port names for gear outside their device-group visibility.
If the device-visibility lookup cannot be answered, a non-admin's request fails closed
with a 503 rather than falling back to an unfiltered list; admins never trigger this
lookup at all.

Each item carries `device_a_name` and `device_b_name` and `device_a_visible` and
`device_b_visible`, whether the caller may read that device. A name is null when it is
withheld (a device the caller may not read, unless the other end is a device under test
they may read), could not be read, or belongs to a device that no longer exists. A failed name read never fails the
list.

`notes`, here and in `GET /api/cabling/connections/{id}`, is answered to an admin or
superadmin; for any other caller it is null, whether or not the connection has notes.

### Find physical paths between devices

```
POST /api/cabling/pathfind
POST /api/cabling/pathfind/batch
Authorization: Bearer <any-authenticated-token>
```

Resolves every shortest physical cable path between a pair of devices (or, for
`/batch`, many pairs against one graph build). Admin and superadmin callers get
whole paths. For a non-admin caller (issue #763):

- a pair naming a device outside the caller's device-group visibility is
  refused. The single route answers `404 Device not found`, the same answer that
  caller gets for a device id that does not exist at all, so the refusal itself
  discloses nothing; the batch route reports that pair in place with
  `reachable: false` and `error` set to the same wording, leaving the rest of
  the batch resolved.
- a transit hop through a device outside the caller's visibility is redacted:
  `device_id` null, `hidden: true`, and no port names. The hop keeps its
  position, so `hop_count`, the path count and reachability are exactly what an
  admin would see and the topology editor keeps working.

Before this, `PathHop.device_id` listed every transit hop to any authenticated
user, which is how the ids for the validate-route oracle above were obtained in
the first place. The visibility lookup fails closed here too: a non-admin gets a
503 rather than an unfiltered path.

### Create a connection

```
POST /api/cabling/connections
Authorization: Bearer <admin-token>
Content-Type: application/json

{
  "device_a_id": "uuid-of-device-a",
  "port_a": "eth0",
  "device_b_id": "uuid-of-device-b",
  "port_b": "eth1",
  "connection_type": "ethernet",
  "notes": "Core uplink between lab switches"
}
```

The body may also carry `sharing`, `exclusive` (the default) or `shared`; every
connection answer carries the field. A new exclusive cable at a device that has no driver
(a patch panel, for example) and already carries a shared cable is refused with 409.

`POST /api/cabling/connections/bulk` (admin or superadmin) creates up to 200 connections in
one request (`{"items": [...]}`) and answers 200 with a report per row: a refused row does
not stop the others. Each row is judged by the same rules, except that a row with `sharing`
`shared` is refused: a shared connection is created on its own. When the device-group check cannot
be made, the whole request is refused with 503 and nothing is created.

### Remove a connection

```
DELETE /api/cabling/connections/{connection_id}
Authorization: Bearer <admin-token>
```

The delete of a shared cable whose chain holds more than one cable is refused with 409
`shared_chain_delete`; make the chain exclusive first.

### Share a chain of connections, or make it exclusive

```
GET   /api/cabling/connections/{connection_id}/sharing-chain
PATCH /api/cabling/connections/{connection_id}
Authorization: Bearer <admin-token>
Content-Type: application/json

{"sharing": "shared", "connection_ids": ["uuid-of-each-cable-of-the-chain"]}
```

Admin and superadmin only. A chain is the connection and every cable reached through
devices that have no driver, such as patch panels; a change acts on all of them
together, and `connection_ids` must name the chain the caller was shown (409
`sharing_chain_differs` otherwise). `GET .../sharing-chain` answers the chain and
whether it may be shared. A chain may be shared only when both ends are Layer 2
switches (422 otherwise), only while execution holds no unreleased wiring on its ports
(409 `sharing_ports_wired`; 503 when execution cannot answer) and no active reservation
wires one (409 `sharing_ports_claimed`); it may be made exclusive only while at most one
active reservation uses it (409 `shared_link_in_use`). The ends of a shared connection are
protected ports for execution (see Manually execute a driver action).

---

## API Reference by Role

What the cells mean:

- `yes`: any caller holding the role; a note after it narrows what they get.
- Empty: the role is refused with 403.
- `open`: no access token is needed.
- `internal`: service to service. Only the `X-Internal-Token` header opens the route, so
  no role does: a missing header is refused with 401, 403, or 422 and a wrong value with
  403 (401 at user-profile).

Every route of every service is in the table, with three exceptions: the per-service
`/version` routes, which share the last row, the generated API documents (`/docs`,
`/redoc`, and `/openapi.json`, open), and the test-only webhook sink described below it.

| Endpoint | Method | User | Admin | Superadmin |
|---|---|:---:|:---:|:---:|
| `/api/auth/register` | POST | open | open | open |
| `/api/auth/login` | POST | open | open | open |
| `/api/auth/refresh` | POST | open | open | open |
| `/api/auth/logout` | POST | open | open | open |
| `/api/auth/login-options` | GET | open | open | open |
| `/api/auth/oidc/login` | GET | open | open | open |
| `/api/auth/oidc/callback` | GET | open | open | open |
| `/api/auth/oidc/exchange` | POST | open | open | open |
| `/api/auth/me` | GET | yes | yes | yes |
| `/api/auth/me/profile` | PATCH | yes (own) | yes (own) | yes (own) |
| `/api/auth/groups` | GET | yes | yes | yes |
| `/api/auth/groups/{id}` | GET | | yes | yes |
| `/api/auth/groups` | POST | | yes | yes |
| `/api/auth/groups/{id}` | PUT | | yes | yes |
| `/api/auth/groups/{id}` | DELETE | | yes | yes |
| `/api/auth/groups/{id}/members` | POST | | yes | yes |
| `/api/auth/groups/{id}/members/{uid}` | DELETE | | yes | yes |
| `/api/auth/groups/{id}/members/bulk` | POST | | yes | yes |
| `/api/auth/groups/{id}/members/bulk-remove` | POST | | yes | yes |
| `/api/auth/groups/user/{user_id}` | GET | yes (any user's) | yes | yes |
| `/api/auth/groups/users/groups` | POST | yes (any users') | yes | yes |
| `/api/auth/users` | GET | | yes | yes |
| `/api/auth/users/{id}/role` | PUT | | | yes (not their own account's or a superadmin's) |
| `/api/auth/users/{id}/federated-identity` | PUT | | | yes |
| `/api/auth/users/{id}/federated-identity/candidates` | GET | | | yes |
| `/api/auth/users/{id}/activate` | POST | | yes | yes |
| `/api/auth/users/{id}/deactivate` | POST | | yes (not their own or the superadmin) | yes (not their own or the superadmin) |
| `/api/auth/users/{id}/profile` | PATCH | yes (own id only) | yes | yes |
| `/api/auth/admin/federated-identities/rewrite-issuer` | POST | | | yes |
| `/api/auth/admin/ldap-sync/status` | GET | | yes | yes |
| `/api/auth/admin/ldap-sync/mappings` | POST | | yes | yes |
| `/api/auth/admin/ldap-sync/mappings` | GET | | yes | yes |
| `/api/auth/admin/ldap-sync/mappings/{id}` | DELETE | | yes | yes |
| `/api/auth/admin/ldap-sync/run` | POST | | yes | yes |
| `/api/auth/admin/ldap-sync/runs` | GET | | yes | yes |
| `/api/auth/admin/ldap-sync/runs/{id}` | GET | | yes | yes |
| `/api/auth/tokens` | POST | | yes (role and principal up to admin) | yes |
| `/api/auth/tokens` | GET | | yes | yes |
| `/api/auth/tokens/{id}` | DELETE | | yes | yes |
| `/api/auth/tokens/exchange` | POST | open | open | open |
| `/api/auth/internal/admins` | GET | internal | internal | internal |
| `/api/auth/internal/users/{id}/contact` | GET | internal | internal | internal |
| `/api/auth/internal/users/{id}/groups` | GET | internal | internal | internal |
| `/api/inventory/templates` | GET | yes (dynamic templates only when visible) | yes | yes |
| `/api/inventory/templates/{id}` | GET | yes (a dynamic template only when visible) | yes | yes |
| `/api/inventory/templates` | POST | | yes | yes |
| `/api/inventory/templates/{id}` | PUT | | yes | yes |
| `/api/inventory/templates/{id}` | DELETE | | yes | yes |
| `/api/inventory/templates/export` | GET | | yes | yes |
| `/api/inventory/templates/import` | POST | | yes | yes |
| `/api/inventory/templates/{id}/internal` | GET | internal | internal | internal |
| `/api/inventory/templates/{id}/recipe-hold/{hypervisor_id}/internal` | GET | internal | internal | internal |
| `/api/inventory/drivers` | GET | yes | yes | yes |
| `/api/inventory/drivers/{id}` | GET | yes | yes | yes |
| `/api/inventory/drivers/{id}/download` | GET | yes | yes | yes |
| `/api/inventory/drivers/{id}/config-schema` | GET | yes | yes | yes |
| `/api/inventory/drivers` | POST | | yes | yes |
| `/api/inventory/drivers/{id}` | PUT | | yes | yes |
| `/api/inventory/drivers/{id}/file` | PUT | | yes | yes |
| `/api/inventory/drivers/{id}` | DELETE | | yes | yes |
| `/api/inventory/devices` | GET | yes (visible devices under test only) | yes | yes |
| `/api/inventory/devices/{id}` | GET | yes (device visible) | yes | yes |
| `/api/inventory/devices/batch` | POST | yes (hidden devices left out) | yes | yes |
| `/api/inventory/devices` | POST | | yes | yes |
| `/api/inventory/devices/{id}` | PUT | | yes | yes |
| `/api/inventory/devices/{id}` | DELETE | | yes | yes |
| `/api/inventory/devices/export` | GET | | yes | yes |
| `/api/inventory/devices/import` | POST | | yes | yes |
| `/api/inventory/import/rehearsal` | POST | | yes | yes |
| `/api/inventory/devices/{id}/internal` | GET | internal | internal | internal |
| `/api/inventory/internal/devices/batch` | POST | internal | internal | internal |
| `/api/inventory/devices/resolve-by-name` | POST | internal | internal | internal |
| `/api/inventory/devices/health-config` | GET | internal | internal | internal |
| `/api/inventory/devices/{id}/status` | POST | internal | internal | internal |
| `/api/inventory/devices/status/batch` | POST | internal | internal | internal |
| `/api/inventory/devices/internal` | POST | internal | internal | internal |
| `/api/inventory/devices/{id}/internal` | DELETE | internal | internal | internal |
| `/api/inventory/drivers/{id}/internal-download` | GET | internal | internal | internal |
| `/api/inventory/hypervisors` | GET | | yes | yes |
| `/api/inventory/hypervisors/{id}` | GET | | yes | yes |
| `/api/inventory/hypervisors` | POST | | yes | yes |
| `/api/inventory/hypervisors/{id}` | PUT | | yes | yes |
| `/api/inventory/hypervisors/{id}` | DELETE | | yes | yes |
| `/api/inventory/hypervisors/{id}/internal` | GET | internal | internal | internal |
| `/api/inventory/hypervisors/by-secret/{id}/internal` | GET | internal | internal | internal |
| `/api/inventory/devices/{id}/ports` | GET | yes (device visible) | yes | yes |
| `/api/inventory/devices/{id}/ports` | POST | | yes | yes |
| `/api/inventory/devices/{id}/ports/bulk` | POST | | yes | yes |
| `/api/inventory/ports/{id}` | GET | yes (port's device visible) | yes | yes |
| `/api/inventory/ports/{id}` | PUT | | yes | yes |
| `/api/inventory/ports/{id}` | DELETE | | yes | yes |
| `/api/inventory/device-groups` | GET | | yes | yes |
| `/api/inventory/device-groups/{id}` | GET | | yes | yes |
| `/api/inventory/device-groups` | POST | | yes | yes |
| `/api/inventory/device-groups/{id}` | PUT | | yes | yes |
| `/api/inventory/device-groups/{id}` | DELETE | | yes | yes |
| `/api/inventory/device-groups/{id}/devices/bulk` | POST | | yes | yes |
| `/api/inventory/device-groups/{id}/devices/bulk-remove` | POST | | yes | yes |
| `/api/inventory/device-groups/{id}/permissions/bulk` | POST | | yes | yes |
| `/api/inventory/device-groups/{id}/permissions/bulk-remove` | POST | | yes | yes |
| `/api/inventory/device-groups/visible-devices` | GET | yes (own `user_id` only) | yes | yes |
| `/api/inventory/device-groups/device/{device_id}` | GET | yes (device visible) | yes | yes |
| `/api/inventory/devices/{id}/config-versions` | GET | yes (device visible) | yes | yes |
| `/api/inventory/devices/{id}/config-versions/diff` | GET | yes (device visible) | yes | yes |
| `/api/inventory/devices/{id}/config-versions/{vid}` | GET | yes (device visible) | yes | yes |
| `/api/inventory/devices/{id}/config-versions/latest/internal` | GET | internal | internal | internal |
| `/api/inventory/devices/{id}/config-versions` | POST | yes (`manage` or active-reservation owner) | yes | yes |
| `/api/inventory/devices/{id}/config-versions/{vid}/restore` | POST | yes (`manage` or active-reservation owner) | yes | yes |
| `/api/inventory/devices/{id}/config-versions/{vid}/apply` | POST | yes (explicit `manage` grant only) | yes | yes |
| `/api/inventory/devices/{id}/config-versions/{vid}/schedule` | POST | yes (`manage` or active-reservation owner) | yes | yes |
| `/api/inventory/devices/{id}/apply-jobs` | GET | yes (device visible) | yes | yes |
| `/api/inventory/devices/{id}/apply-jobs/internal` | GET | internal | internal | internal |
| `/api/inventory/apply-jobs/{id}` | GET | yes (job's device visible) | yes | yes |
| `/api/inventory/apply-jobs/{id}/confirm` | POST | yes (`manage` or active-reservation owner) | yes | yes |
| `/api/inventory/apply-jobs/{id}` | DELETE | yes (job creator only) | yes | yes |
| `/api/reservations/` | POST | yes (visible devices only) | yes | yes |
| `/api/reservations/` | GET | yes (own only) | own, or all with `all=true` | own, or all with `all=true` |
| `/api/reservations/calendar` | GET | yes (reservations whose every device is visible) | yes | yes |
| `/api/reservations/availability` | POST | yes (visible devices only) | yes | yes |
| `/api/reservations/{id}` | GET | yes (owner only) | yes (owner only) | yes (owner only) |
| `/api/reservations/{id}` | PATCH | yes (owner only) | any reservation, PENDING or ACTIVE; adds to another user's only devices the owner can see | any reservation, PENDING or ACTIVE; adds to another user's only devices the owner can see |
| `/api/reservations/{id}/owner-device-access` | GET | owner only; answers only that nothing is judged | owner or admin; another regular user's reservation answers the device ids its owner can see | owner or admin; another regular user's reservation answers the device ids its owner can see |
| `/api/reservations/{id}` | DELETE | yes (owner only) | any reservation | any reservation |
| `/api/reservations/{id}/release` | PUT | yes (owner only) | any reservation, ACTIVE | any reservation, ACTIVE |
| `/api/reservations/{id}/long-running` | PUT | owner only, PENDING or ACTIVE | owner only, PENDING or ACTIVE | owner only, PENDING or ACTIVE |
| `/api/reservations/{id}/long-running` | DELETE | owner only, PENDING or ACTIVE | owner only, PENDING or ACTIVE | owner only, PENDING or ACTIVE |
| `/api/reservations/{id}/activity` | GET | owner only, any status | owner or admin, any status | owner or admin, any status |
| `/api/reservations/{id}/fork` | GET | owner only | owner or admin | owner or admin |
| `/api/reservations/{id}/fork/canvas` | PUT | owner only, ACTIVE only | owner or admin, ACTIVE only | owner or admin, ACTIVE only |
| `/api/reservations/{id}/fork/save` | POST | owner only, ACTIVE only | owner or admin, ACTIVE only | owner or admin, ACTIVE only |
| `/api/reservations/{id}/fork/versions/{vid}` | GET | owner only, any status | owner or admin, any status | owner or admin, any status |
| `/api/reservations/{id}/fork/versions/{vid}/restore` | POST | owner only, ACTIVE only | owner or admin, ACTIVE only | owner or admin, ACTIVE only |
| `/api/reservations/{id}/wiring-status` | GET | owner only, any status | owner or admin, any status | owner or admin, any status |
| `/api/reservations/{id}/wiring/retry` | POST | owner only, not PENDING/PENDING_PROVISION | owner or admin, not PENDING/PENDING_PROVISION | owner or admin, not PENDING/PENDING_PROVISION |
| `/api/reservations/internal/{id}/provision-result` | POST | internal | internal | internal |
| `/api/reservations/internal/{id}` | GET | internal | internal | internal |
| `/api/reservations/internal/active` | GET | internal | internal | internal |
| `/api/reservations/internal/active-users` | GET | internal | internal | internal |
| `/api/reservations/internal/held-devices` | GET | internal | internal | internal |
| `/api/reservations/internal/by-topology/{topology_id}` | GET | internal | internal | internal |
| `/api/reservations/internal/by-device/{device_id}` | GET | internal | internal | internal |
| `/api/reservations/internal/names` | POST | internal | internal | internal |
| `/api/reservations/purpose-categories` | GET | yes | yes | yes |
| `/api/reservations/{id}/purpose-category` | PATCH | owner only, any status | owner or admin, any status | owner or admin, any status |
| `/api/reservations/admin/purpose-review` | GET | | yes | yes |
| `/api/reservations/admin/purpose-review/{id}/accept` | POST | | yes | yes |
| `/api/reservations/admin/purpose-review/{id}/dismiss` | POST | | yes | yes |
| `/api/reservations/admin/purpose-review/{id}/classify` | POST | | yes | yes |
| `/api/reservations/admin/purpose/backfill` | POST | | yes | yes |
| `/api/reservations/reports/utilization` | GET | | yes | yes |
| `/api/reservations/reports/utilization.csv` | GET | | yes | yes |
| `/api/cabling/connections` | GET | yes (an end on a visible device; no `notes`) | yes | yes |
| `/api/cabling/connections/{id}` | GET | yes (an end on a visible device; no `notes`) | yes | yes |
| `/api/cabling/connections` | POST | | yes | yes |
| `/api/cabling/connections/bulk` | POST | | yes | yes |
| `/api/cabling/connections/{id}` | DELETE | | yes | yes |
| `/api/cabling/connections/{id}` | PATCH | | yes | yes |
| `/api/cabling/connections/{id}/sharing-chain` | GET | | yes | yes |
| `/api/cabling/pathfind` | POST | yes, filtered to visible devices | yes | yes |
| `/api/cabling/pathfind/batch` | POST | yes, filtered to visible devices | yes | yes |
| `/api/cabling/topologies` | GET | yes | yes | yes |
| `/api/cabling/topologies/{id}` | GET | yes | yes | yes |
| `/api/cabling/topologies/{id}/validate` | POST | creator, filtered to visible devices | yes | yes |
| `/api/cabling/topologies` | POST | yes | yes | yes |
| `/api/cabling/topologies/{id}` | PUT | creator | yes | yes |
| `/api/cabling/topologies/{id}` | DELETE | creator | yes | yes |
| `/api/cabling/topologies/export` | GET | yes; a device they may not see keeps the name saved with the topology | yes | yes |
| `/api/cabling/topologies/import` | POST | create yes; update creator, per row; filtered to visible devices | yes | yes |
| `/api/cabling/topologies/{id}/clone` | POST | yes | yes | yes |
| `/api/cabling/topologies/{id}/versions` | GET | yes | yes | yes |
| `/api/cabling/topologies/{id}/versions/diff` | GET | yes | yes | yes |
| `/api/cabling/topologies/{id}/versions/{vid}` | GET | yes | yes | yes |
| `/api/cabling/topologies/{id}/versions/{vid}/restore` | POST | creator | yes | yes |
| `/api/cabling/templates` | GET | yes | yes | yes |
| `/api/cabling/templates` | POST | yes | yes | yes |
| `/api/cabling/templates/{id}` | GET | yes | yes | yes |
| `/api/cabling/templates/{id}` | PUT | creator | yes | yes |
| `/api/cabling/templates/{id}` | DELETE | creator | yes | yes |
| `/api/cabling/templates/from-topology/{topology_id}` | POST | yes | yes | yes |
| `/api/cabling/templates/{id}/instantiate` | POST | yes | yes | yes |
| `/api/cabling/topologies/{id}/validate/internal` | POST | internal | internal | internal |
| `/api/cabling/connections/internal` | GET | internal | internal | internal |
| `/api/cabling/connections/internal/by-port` | GET | internal | internal | internal |
| `/api/cabling/fabric/internal` | GET | internal | internal | internal |
| `/api/cabling/internal/forks` | POST | internal | internal | internal |
| `/api/cabling/internal/forks` | GET | internal | internal | internal |
| `/api/cabling/internal/forks/devices/batch` | POST | internal | internal | internal |
| `/api/cabling/internal/forks/{reservation_id}` | GET | internal | internal | internal |
| `/api/cabling/internal/forks/{reservation_id}/canvas` | PUT | internal | internal | internal |
| `/api/cabling/internal/forks/{reservation_id}/save` | POST | internal | internal | internal |
| `/api/cabling/internal/forks/{reservation_id}/validate` | POST | internal | internal | internal |
| `/api/cabling/internal/forks/{reservation_id}/device-set` | PUT | internal | internal | internal |
| `/api/cabling/internal/forks/{reservation_id}/prune-devices` | POST | internal | internal | internal |
| `/api/cabling/internal/forks/{reservation_id}/archive` | POST | internal | internal | internal |
| `/api/cabling/internal/forks/{reservation_id}/versions/{vid}` | GET | internal | internal | internal |
| `/api/cabling/internal/forks/{reservation_id}/versions/{vid}/restore` | POST | internal | internal | internal |
| `/api/cabling/internal/forks/by-device/{device_id}` | GET | internal | internal | internal |
| `/api/cabling/internal/protected-ports` | GET | internal | internal | internal |
| `/api/acl/grants` | GET | | yes | yes |
| `/api/acl/grants/{id}` | GET | | yes | yes |
| `/api/acl/grants` | POST | | yes | yes |
| `/api/acl/grants/{id}` | DELETE | | yes | yes |
| `/api/acl/check` | POST | yes (own `user_id` only) | yes | yes |
| `/api/acl/check/batch` | POST | yes (own `user_id` only) | yes | yes |
| `/api/acl/resources` | GET | yes (own `user_id` only) | yes | yes |
| `/api/acl/internal/check` | POST | internal | internal | internal |
| `/api/secrets/secrets` | GET | yes (secrets with a `view` or `manage` grant) | yes | yes |
| `/api/secrets/secrets/{id}` | GET | yes (`view` or `manage` grant) | yes | yes |
| `/api/secrets/secrets/{id}/value` | GET | yes (`manage` grant) | yes | yes |
| `/api/secrets/secrets` | POST | | yes | yes |
| `/api/secrets/secrets/{id}` | PUT | | yes | yes |
| `/api/secrets/secrets/{id}` | DELETE | | yes | yes |
| `/api/secrets/keys/rotate` | POST | | yes | yes |
| `/api/secrets/internal/secrets` | POST | internal | internal | internal |
| `/api/secrets/internal/secrets/{id}` | DELETE | internal | internal | internal |
| `/api/secrets/internal/secrets/{id}/value` | GET | internal | internal | internal |
| `/api/secrets/internal/secrets/by-name/{name}/value` | GET | internal | internal | internal |
| `/api/execution/runs` | GET | yes (owner, with `reservation_id`) | yes | yes |
| `/api/execution/runs/{id}` | GET | | yes | yes |
| `/api/execution/runs/{id}/commands` | GET | yes (owner of the run's reservation, device visible) | yes | yes |
| `/api/execution/execute` | POST | yes (`configure` only, with device `manage` grant) | yes | yes |
| `/api/execution/runs/{id}/retry` | POST | | yes | yes |
| `/api/execution/reservations/{id}/wiring/redrive-pinned-releases` | POST | | yes | yes |
| `/api/execution/reservations/{id}/wiring/{layer}/{row_id}/settle` | POST | | yes | yes |
| `/api/execution/execute/internal` | POST | internal | internal | internal |
| `/api/execution/device-check` | POST | internal | internal | internal |
| `/api/execution/internal/wiring/unreleased-ports` | POST | internal | internal | internal |
| `/api/execution/internal/reservations/{id}/wiring-status` | GET | internal | internal | internal |
| `/api/execution/internal/reservations/{id}/wiring/retry` | POST | internal | internal | internal |
| `/api/execution/internal/dynamic-instances/live-count` | GET | internal | internal | internal |
| `/api/execution/internal/validate-package` | POST | internal | internal | internal |
| `/api/execution/drivers/{id}/config-schema` | GET | internal | internal | internal |
| `/api/execution/device-health/{device_id}` | GET | yes (device visible; any other device answers as unpolled) | yes | yes |
| `/api/execution/device-health` | GET | | yes | yes |
| `/api/ai/status` | GET | open | open | open |
| `/api/ai/quota` | GET | yes (own) | yes (own) | yes (own) |
| `/api/ai/generate` | POST | yes | yes | yes |
| `/api/ai/commit` | POST | yes (as the caller) | yes | yes |
| `/api/ai/reservations/{id}/assistant` | POST | owner of the reservation only | owner of the reservation only | owner of the reservation only |
| `/api/ai/reservations/{id}/assistant/stream` | POST | owner of the reservation only | owner of the reservation only | owner of the reservation only |
| `/api/ai/classify-purpose/preview` | POST | yes (403 while the feature is off) | yes (403 while the feature is off) | yes (403 while the feature is off) |
| `/api/ai/internal/classify-purpose` | POST | internal | internal | internal |
| `/api/ai/templates/suggest-identity` | POST | | yes | yes |
| `/api/ai/usage` | GET | | yes | yes |
| `/api/ai/recipes/draft` | POST | | yes (403 while the feature is off) | yes (403 while the feature is off) |
| `/api/ai/recipes/draft/{id}` | GET | | yes (403 while the feature is off) | yes (403 while the feature is off) |
| `/api/ai/recipes/draft/{id}/refine` | POST | | yes (403 while the feature is off) | yes (403 while the feature is off) |
| `/api/v1/reservations` | POST | yes (as the caller) | yes | yes |
| `/api/v1/reservations` | GET | yes (as the caller) | yes | yes |
| `/api/v1/reservations/{id}` | GET | yes (as the caller) | yes | yes |
| `/api/v1/reservations/{id}` | DELETE | yes (as the caller) | yes | yes |
| `/api/v1/reservations/{id}/release` | PUT | yes (as the caller) | yes | yes |
| `/api/v1/reservations/{id}/wiring-status` | GET | yes (as the caller) | yes | yes |
| `/api/v1/webhooks` | POST | | yes | yes |
| `/api/v1/webhooks` | GET | | yes | yes |
| `/api/v1/webhooks/{id}` | GET | | yes | yes |
| `/api/v1/webhooks/{id}` | PATCH | | yes | yes |
| `/api/v1/webhooks/{id}` | DELETE | | yes | yes |
| `/api/v1/webhooks/{id}/deliveries` | GET | | yes | yes |
| `/api/notifications/notifications` | GET | yes (own rows) | yes (own rows) | yes (own rows) |
| `/api/notifications/notifications/unread-count` | GET | yes (own rows) | yes (own rows) | yes (own rows) |
| `/api/notifications/notifications/{id}/read` | PATCH | yes (own rows) | yes (own rows) | yes (own rows) |
| `/api/notifications/notifications/read-all` | POST | yes (own rows) | yes (own rows) | yes (own rows) |
| `/api/notifications/notifications/{id}` | DELETE | yes (own rows) | yes (own rows) | yes (own rows) |
| `/api/notifications/notifications/preferences` | GET | yes (own) | yes (own) | yes (own) |
| `/api/notifications/notifications/preferences` | PUT | yes (own) | yes (own) | yes (own) |
| `/api/user-profile/preferences` | GET | yes (own) | yes (own) | yes (own) |
| `/api/user-profile/preferences` | PUT | yes (own) | yes (own) | yes (own) |
| `/api/user-profile/preferences` | PATCH | yes (own) | yes (own) | yes (own) |
| `/api/user-profile/preferences` | DELETE | yes (own) | yes (own) | yes (own) |
| `/api/user-profile/preferences/internal` | GET | internal | internal | internal |
| `/api/config/status` | GET | open | open | open |
| `/api/config/schema` | GET | open | open | open |
| `/api/config/login` | POST | open | open | open |
| `/api/config/change-password` | POST | configuration session | configuration session | configuration session |
| `/api/config/settings` | GET | configuration session | configuration session | configuration session |
| `/api/config/settings` | PUT | configuration session, password changed | configuration session, password changed | configuration session, password changed |
| `/api/config/apply` | POST | configuration session, password changed | configuration session, password changed | configuration session, password changed |
| `/api/config/apply/last` | GET | configuration session | configuration session | configuration session |
| `/api/auth/health` | GET | open | open | open |
| `/api/inventory/health` | GET | open | open | open |
| `/api/reservations/health` | GET | open | open | open |
| `/api/cabling/health` | GET | open | open | open |
| `/api/acl/health` | GET | open | open | open |
| `/api/execution/health` | GET | open | open | open |
| `/api/user-profile/health` | GET | open | open | open |
| `/api/ai/health` | GET | open | open | open |
| `/api/notifications/health` | GET | open | open | open |
| `/api/v1/health` | GET | open | open | open |
| `/api/secrets/health` | GET | open | open | open |
| `/api/config/health` | GET | open | open | open |
| `/api/<service>/version` | GET | open | open | open |

`GET /version` (issue #846) is unauthenticated on all 12 services, exactly like `/health`,
and returns `service`, `version`, `build` (the `git describe` string, which includes the
short commit hash), and `build_date`. Through the gateway it is `/api/<service>/version`,
with two irregular prefixes: `/api/ai/version` for ai-orchestrator and `/api/v1/version`
for integration. That last one answers on the published external facade but is
deliberately excluded from its OpenAPI document, so it is not part of the `/api/v1`
contract. The web UI shows only the version before login; the API itself returns the
full build string to any caller, so treat the commit hash as public on a reachable
deployment.

`POST /api/auth/logout` carries no auth dependency; it revokes the refresh token passed
in the request body, mirroring `/login` and `/refresh`. `GET /api/auth/login-options`
tells the login page which sign-in methods the deployment offers, in every mode. The
three `/api/auth/oidc/` routes (single sign-on, ADR 0016) answer 404 unless
`AUTH_METHOD=oidc`; they take no
bearer token, and the callback and the exchange act only for a browser holding the
one-time cookie the previous step set. `PATCH /api/reservations/{id}`
applies to a reservation the caller owns, and for an admin or superadmin to any user's
reservation (issue #2164); a regular user who does not own it gets 404. A device a
regular user adds must be visible to them, else 403; a device already on the reservation
may stay or be taken off whether or not they can still see it (issue #2281). An admin or
superadmin who adds devices to another user's reservation may add only devices that
user can see. An owner who is an active admin or superadmin sees every device by role,
so nothing is judged. For any other owner, an added device outside their visibility is
refused with 403 `The reservation's owner does not have access to one or more of the
devices being added`. When the owner's role or visibility cannot be read the edit is
refused with 503 and nothing changes (RES-PATCH-7). The same rule covers an admin's or
superadmin's `PUT /api/reservations/{id}/fork/canvas` (the editor's autosave of the
draft) on another user's reservation: a device the draft names that is not already on
the reservation is judged for the owner, with the same 403 and 503, and a refused draft
is not stored (RES-FORK-4). `GET /api/reservations/{id}/owner-device-access` (issue
#2169, RES-PATCH-16) answers the same judgement in advance, so the page can mark the
devices a save would refuse: for another regular user's reservation, the device ids its
owner can see, which `GET /api/inventory/device-groups/visible-devices` already answers
an admin for any user; for the caller's own reservation, and for an owner who is an
active admin or superadmin, only that nothing is judged. A regular user who does not own
the reservation gets 404, and an owner's role or visibility that cannot be read is 503.

`GET /api/reservations/` defaults to the caller's own reservations. Admins and
superadmins may pass `all=true` to list every user's reservations; a non-admin who
passes `all=true` is rejected with 403 `Only admins can list all reservations` (issue
#340). The search and filter parameters (`search`, `status`, `purpose_category`,
`starts_after`, `starts_before`, `ends_after`, `ends_before`, issue #959, and the
repeatable exact `id`, issue #2164) only narrow the
row set the caller may already see: they apply inside the own-reservations scope, or
inside the admin `all=true` view, never around it, and `all=true` stays admin-only with
any combination of them. `DELETE /api/reservations/{id}` lets an admin or superadmin cancel any
reservation, not just their own; a non-admin cancelling a reservation they do not own
still gets 404. An admin cancelling a reservation they do not own is recorded in the
reservation's `cancelled_by` field (an owner self-cancel leaves it null), and emits the
same `reservation.cancelled` event as an owner self-cancel.
`PUT /api/reservations/{id}/release` ends an `ACTIVE` reservation early for its owner,
and for an admin or superadmin on any user's reservation (issue #2164; the UI's
`canReleaseAs` matches it); a regular user who does not own it gets 404.
`PUT` and `DELETE /api/reservations/{id}/long-running` (issue #1943) are owner-only for
every role too: the holder declares and clears a long-running test, and anyone else, an
admin or superadmin included, gets the 404 an unknown id gets. Both answer 409 on a
reservation that is not `PENDING` or `ACTIVE`. Anyone who can read the reservation
(its owner by id, and everyone a list or the calendar shows it to) reads the declaration;
the purpose review LIST does not carry it, and only the review's accept and dismiss
answers do.
`GET /api/reservations/{id}/activity` (issue #1944) answers reserved and active
device-hours through HERD to the owner or any admin, the fork routes' rule; anyone else
gets the 404 an unknown id gets. No field names a user or ranks devices. `GET /api/reservations/`
puts the two totals on each row it lists as `activity`, so an admin's `all=true` list shows
them for every user's; every other route, the calendar included, answers `activity` as null.
A reservation's `wiring_refusal` (why an `ACTIVE` reservation has no wiring, RES-FORK-21)
is answered with the reservation to whoever that route answers. Its owner reads it on
the detail (`GET /{reservation_id}` answers no one else, not even an admin) and on
their own list. An admin also reads another user's on `GET /?all=true`,
`PATCH /{reservation_id}`, `PATCH /{reservation_id}/purpose-category`, and the purpose review's accept and dismiss
routes. The calendar answers it as null on every reservation the caller does not own
unless the caller is an admin or superadmin. It names only ports on the reservation's
own devices. Only the owner is notified of a refusal (RES-FORK-23), through their own
notifications.
A reservation's `device_added_at` (when each device joined it, issue #2320, RES-VIEW-11)
has the same readers on the same routes, and `PATCH /{reservation_id}`, but only while the
reservation is `ACTIVE`; in any other status every route answers it empty.
A reservation's `device_names` (the name each device had when it joined, issue #2150,
RES-VIEW-10) is read by the reservation's owner and by admins and superadmins, and only
once the reservation is `COMPLETED`, `CANCELLED`, or `FAILED`: in any other status every
route answers it empty, to them too. The owner reads it on the detail, their own list, the
calendar, and the answers of `PUT /{reservation_id}/release` and
`PATCH /{reservation_id}/purpose-category`. An admin reads another user's on
`GET /?all=true`, the calendar, those two answers, and the purpose review's accept and
dismiss routes.
The calendar answers it empty to anyone else, on every reservation they do not own. The
utilization report, which only admins may read, names its devices from the same names
(OPS-REPORT-25). The `/api/v1` facade carries none.

The `/api/v1/reservations` routes (the integration service's versioned facade) take any
valid JWT and forward it to the reservations service, so every ownership, visibility,
and admin rule above is applied there as the real caller: "as the caller" means the
facade adds no rule of its own. The `/api/v1/webhooks` routes are admin or superadmin
(`403 Admin or superadmin role required` otherwise). The `/api/notifications` routes take
any valid JWT and act only on the caller's own notifications: another user's
notification id answers 404 `Notification not found`, and there is no admin view of
other users' rows. The two preference routes forward the caller's JWT to user-profile,
which reads and writes the caller's own preferences.

The two profile routes (issue #1252) write only `full_name`, `contact_email`, and
`phone`. `PATCH /api/auth/me/profile` edits the caller's own account.
`PATCH /api/auth/users/{id}/profile` is one route for self or admin, judged by the
effective role and deliberately not role-gated: an admin or the superadmin may name any
account, active or not, the superadmin's included; a user may name only their own id,
and any other id answers 404 `User not found`, byte-identical to an unknown id and
decided before any read of the named account, the same own-rows convention as `/api/notifications`. An
unknown key (`role`, `email`, `username`, `is_active`, and so on) is a 422; role and
activation keep their own routes.

The inventory config-version and apply-job rows follow the rules in "Reservation-owner
widening for device-config writes" above. The read routes answer a non-admin outside the
device's groups with the same 404 an unknown id gets (`Device not found`, or `Apply job
not found` for a job, judged by the job's own device). The write routes answer 404 for
an unknown device before they check authorization, so a 403 means the device exists;
apply and schedule also check the version first (`Config version not found`), while
restore checks it after authorization. Confirm checks the job exists (404, with no
authority lookup), then authorization, then that the job is a successful dry run (409
otherwise), so a caller without authority learns only that the job exists (issue #1113).
An admin passes every authorization check. Apply and schedule then refuse a driver whose connection type has
no `configure` with 409 `driver_cannot_configure`. Cancelling a job (`DELETE
/apply-jobs/{id}`) is open to its creator and to admins, and only while it is `pending`:
anything else, including a cancel that loses to the scheduler claiming the job, is 409
`Job is '<status>', not cancellable`.

The integration service also registers a test-only webhook sink, `POST /webhooks/echo`
(accepts a `delay_ms` query parameter, clamped to 10 seconds) and
`GET /webhooks/echo/hits?event_id=...` (how many POSTs carried that payload `event_id`).
Both are excluded from the OpenAPI document, and they exist only when
`WEBHOOK_TEST_SINK_ENABLED=true`, which only `docker-compose.override.yml` sets;
`make prod` never registers them (`services/integration/app/routers/webhooks.py`). Neither
is open through the gateway (issue #1107): the POST takes no token, because its sender is
integration's own delivery worker posting to `http://integration:8000/webhooks/echo`, but
it refuses with 403 any request carrying `X-Forwarded-For` or `X-Real-Ip`, the headers
Traefik adds to every request it forwards, so it answers only callers inside the stack
network; the hit count is admin or superadmin only, like the subscription routes.

---

## Where the web UI and the API differ

The web UI offers a control the API then refuses:

- The device page shows New version, Restore, and Apply under Configuration history to
  everyone who can open the device. The service answers 403 to a user without the right
  (see "Reservation-owner widening for device-config writes" above).
- The topology editor opens any topology for any user, with its Save button. Only the
  creator, an admin, or a superadmin can save (403 otherwise). Deleting is offered only to
  them.
- The new-template form opens at its own address (`/templates/new`) for any user, though
  only an admin is shown the button that leads there; its Save is refused with 403.

The API offers something the web UI has no control for:

- activating and deactivating an account, and the three single sign-on recovery routes;
- the execution run list and detail, the manual execute, the run retry, the re-drive of
  pinned releases, and the settle of a wiring row by hand;
- revealing a secret's value;
- the ACL permission checks and the list of resources a grant opens;
- creating a topology template from a canvas, and changing one (the UI saves a topology as
  a template, uses it, and deletes it);
- the caller's AI token quota and the AI usage report.

---

## LDAP / Active Directory authentication

When `AUTH_METHOD=ldap` (see [ENV_VARS.md](ENV_VARS.md#ldap--active-directory)):

- Login verifies the submitted password via an LDAP bind instead of bcrypt.
- On first successful bind, a HERD `User` row is created with `auth_source=ldap`
  and no local password hash. Subsequent logins reuse that row.
- `/register` returns 409 because account creation is driven by the directory.
- Role assignment (`user`, `admin`, `superadmin`) and `UserGroup` membership
  are still managed entirely inside HERD. Promote LDAP-provisioned users to
  `admin` or add them to groups using the existing admin UI / endpoints.
- Directory group sync (ADR 0011, `docs/design/0011-ldap-group-sync.md`,
  issue #38) is fully delivered, all 6 phases: admins can map
  directory groups to HERD groups (`/api/auth/admin/ldap-sync/mappings`),
  trigger a reconcile on demand with `POST /api/auth/admin/ldap-sync/run`
  (202; poll `/runs`), opt in to the deactivation/reactivation sweep
  (`LDAP_SYNC_DEACTIVATION_ENABLED`, dark by default; a two-term circuit
  breaker guards mass deactivation, and only sync-deactivated users are
  ever auto-reactivated; admin intent via
  `/api/auth/users/{id}/activate|deactivate` always outranks the
  directory), and opt in to a background loop that runs the same reconcile
  on an interval (`LDAP_GROUP_SYNC_ENABLED`, also dark by default;
  `LDAP_SYNC_INTERVAL_SECONDS` sets the cadence, and the loop also prunes
  `ldap_sync_runs` rows older than `LDAP_SYNC_RUNS_RETENTION_DAYS`). The
  admin UI (`/admin/ldap-sync`, phase 6) covers mapping CRUD and sync-now
  plus run history, reading mode context from
  `GET /api/auth/admin/ldap-sync/status`. Role assignment never syncs;
  HERD stays the authority for role.
