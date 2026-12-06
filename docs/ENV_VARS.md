# Environment Variables Reference

Every environment variable HERD reads, where it's consumed, and what it does. Values saved through the config UI take precedence over `.env`; a `config.json` that exists only from first-run auto-bootstrap does not (details below).

## Precedence (highest to lowest)

1. `config.json` once saved through the config UI, at `/data/herd-config/config.json` (the directory is overridable via `HERD_CONFIG_DATA_DIR`)
2. `os.environ` (shell / `.env` / docker compose environment block)
3. Auto-bootstrapped `config.json` (marked by a sibling `config.bootstrapped` file; a copy of the environment serving as fallback)
4. In-code defaults (usually dev-friendly values)

Which rung the file occupies depends on how it came to exist:

- A `config.json` created solely by the first-run auto-bootstrap (below) is a copy of the environment, not an operator decision. The config service writes a `config.bootstrapped` marker beside it and the file ranks below the environment, so a stack driven purely by `.env` behaves exactly as it always has: edit `.env`, recreate containers, done.
- The first real save through the config UI deletes the marker. From then on the file outranks the environment for every key it carries, which is what makes Save and Restart actually take effect: container env vars are fixed at container creation, so with env-first ordering a config-UI save could never change a running deployment.

Guard rails, in both modes:

- An empty string saved in `config.json` means "unset": the key falls through to the environment, so clearing an optional field in the UI hands it back to `.env`. Required fields cannot be cleared in the UI (the save is rejected); to hand a required key back to the environment, edit or delete `config.json` on the `herd-config` volume (deleting it re-runs the auto-bootstrap on the next config-service start).
- A `DATABASE_URL` set in the environment always outranks the URL derived from the file's `POSTGRES_*` values; the derived form hardcodes the in-compose `postgres:5432` host and exists only as a fallback.
- Keys outside the config schema (the dev/test knobs, `SECRETS_KEK`, and so on) never appear in `config.json` and always resolve from the environment.
- A `config.json` path that does not hold a readable JSON object (unparseable, not UTF-8, a list or a scalar, a directory, a FIFO, a dangling link, an unreadable file) is judged by who wrote it. While `config.bootstrapped` is beside it, it is the first-boot copy of the environment: each service logs one WARNING naming the path and the reason and resolves every key from the environment. Without the marker it holds settings an operator chose, and every service but config refuses to start with an error naming the path, the reason, and the remedy, rather than run on environment defaults that could differ from those settings (an `AUTH_METHOD` of `ldap` falling back to `local`, a rotated secret coming back); see [TROUBLESHOOTING.md](TROUBLESHOOTING.md#a-service-exits-at-startup-naming-configjson). The config service keeps serving its page either way. A value of the wrong type inside a valid file (`"LOG_LEVEL": 5`) does stop the service at startup: that setting refuses it, as it refuses a bad environment value, and the error names the setting, never the value.

Upgrading from a version without the marker: an existing `config.json` with no `config.bootstrapped` beside it is treated as UI-saved (file-first). To hand control back to the environment, create an empty `config.bootstrapped` file next to `config.json` on the volume.

## First-run auto-bootstrap

On the very first `make up`, the config service writes `/data/herd-config/config.json` automatically from the process environment when every required variable below is present and non-empty. That file is what gates the login page, so a complete `.env` now unlocks login without visiting the config UI. If any required var is missing the config service logs a warning listing them, skips the bootstrap, and the login page keeps directing you to the wrench icon.

The config page's own login password is set by `CONFIG_ADMIN_PASSWORD`. When you set it (in `.env` or the environment), that is the config-UI password and the config write surface is unlocked immediately. When it is unset, the config service generates a random password on first boot and logs it once at WARNING (read it with `docker compose logs config`); the write and apply endpoints stay locked with HTTP 403 until you log in and change the password. The logged password stays a valid config login until it is changed, so anyone who can read the config container's log (or a log shipper that collects it) can sign in to the config page with it: set `CONFIG_ADMIN_PASSWORD`, or change the generated password promptly, and treat that log as sensitive until you do. There is no longer a hardcoded default password. The related `CONFIG_SESSION_SECRET` pins the config session-token signing key across replicas; when unset, a random per-process key is used.

## Config editor populates from env

The wrench-icon config editor shows every schema field that is present in the config container's environment even when `config.json` is missing the key; secrets sourced from env are still rendered as `********`. If a field is set both in `config.json` and in the environment, the file value wins in the editor (it represents an explicit save), and the services resolve it the same way at runtime, so what the editor shows is what the stack runs with.

For the config service to see these env vars, `docker-compose.yml` maps them into the container via the `environment:` block with one line for every schema field (the `POSTGRES_*`, `AUTH_*`, `LDAP_*`, `OIDC_*`, `SUPERADMIN_*`, `INTERNAL_API_TOKEN`, `CORS_ORIGINS`, `NATS_URL`, `AI_*`, `ANTHROPIC_API_KEY`, and `LOG_LEVEL` passthroughs): `${KEY:-default}` with the schema's default where the schema has one, and `${KEY}` or `${KEY:-}` where it has none. For `AUTH_METHOD` and every `OIDC_*` key the config service's line equals auth's, in every compose file that sets one of them for either service, so the config page judges the values auth runs with. `services/config/tests/test_oidc_settings.py` pins both.

## Required

These must be set before the stack will run. The config service first-run flow will force-prompt for any that aren't already set via `.env`. `make init` (issue #1310, [FRESH_SETUP.md](../FRESH_SETUP.md) step 2) creates `.env` from `.env.example` and generates them in the formats below: `POSTGRES_USER` and `POSTGRES_DB` are `herd`, `POSTGRES_PASSWORD`, `AUTH_SECRET_KEY`, and `INTERNAL_API_TOKEN` are 64 hex digits, `SECRETS_KEK` is base64 of 32 bytes (in a `.env` it creates, or in place of a placeholder), and the superadmin seed is `admin@localhost`, `admin`, and a random 24-character password (in place of the template's placeholders). It never changes a value that is set.

| Variable | Example / format | Used by | Purpose |
|---|---|---|---|
| `AUTH_SECRET_KEY` | 64-char hex string (`openssl rand -hex 32`) | every backend service (auth, inventory, reservations, cabling, acl, execution, ai-orchestrator, user-profile, notifications, integration, secrets) | HMAC secret used to sign and verify JWTs. MUST match across all services. Changing it invalidates every existing token. You set it once as `AUTH_SECRET_KEY`; `docker-compose.yml` passes it into every backend service as `SECRET_KEY` (the config service sees the `AUTH_SECRET_KEY` name, since that is the config-schema key). Every one of those services refuses to start when it is blank (empty, white space, or only invisible characters such as a zero-width space) or still a placeholder (any value that, trimmed, starts with `<` and ends with `>`, such as the `.env.example` line), with `AUTH_SECRET_KEY is unset, blank, or still a placeholder; set it in .env, or in the config UI if a configuration was saved there, to a random value, for example the output of openssl rand -hex 32`. Under compose a line missing from `.env` arrives as blank and gets the same message; a service process started outside compose with no `SECRET_KEY` at all fails with pydantic's `secret_key Field required` instead. A value shaped like a key (anything containing `-----BEGIN `, so a full PEM block, a lone BEGIN line, or a truncated block; an ssh or ecdsa key, `ssh-` or `ecdsa-sha2-` after any leading white space; a JSON Web Key, that is a JSON value carrying a `kty` member), one that is not valid UTF-8, or any other value PyJWT cannot sign and verify an HS256 token with is refused with `AUTH_SECRET_KEY cannot be used as an HMAC secret; set it in .env, or in the config UI if a configuration was saved there, to a random value, for example the output of openssl rand -hex 32`. A value shorter than 32 bytes starts but logs one plain-text warning giving its length. A value saved in the config UI outranks `.env`, so a refused value there stops the services the same way; the config UI's save and first-boot bootstrap refuse a blank or placeholder value before writing it. The rule lives in `herd_common.auth_settings`, with a standard-library copy in the config service's `app/auth_rules.py`. It also keys the fingerprints in the single sign-on recovery audit lines (`docs/OPERATIONS.md`, Comparing fingerprints): rotating it changes every fingerprint, so lines from before a rotation cannot be compared with values computed after it. |
| `INTERNAL_API_TOKEN` | 64-char hex string | every backend service (auth, reservations, inventory, execution, cabling, user-profile, notifications, secrets, ai-orchestrator, acl, integration) | Shared secret for service-to-service calls that use the `X-Internal-Token` header. Must match across all services that speak to each other. ai-orchestrator uses it to call execution's internal validate-package endpoint for recipe drafting, to read inventory's and cabling's internal device, template, apply-job, and fork routes for the purpose classification signals, to check the token on its own internal classify route, and (issue #1039) to read reservations' internal `GET /internal/{id}` when the idle-conversation sweeper decides whether a transcript is still owed to the classifier. acl reads it as of issue #704, for the internal-token `POST /internal/check` route the apply-job fire-time authority re-check calls; `docker-compose.yml` passes it to the acl service block for that route. integration reads it as of issue #1106, to read each webhook signing key from the secrets service's internal `GET /internal/secrets/{id}/value` before a delivery; unset there, every delivery to a subscription is a `failed` row with `signing key unavailable` and the event is retried. |
| `SECRETS_KEK` | base64-encoded 32 bytes (`python3 -c "import os,base64; print(base64.b64encode(os.urandom(32)).decode())"`) | secrets | Key-encryption key for the credential store. No default: the secrets service refuses to boot without a valid value (the dev/test compose override supplies a dev-only key; production must set it). Losing it makes stored secrets unrecoverable. |
| `SECRETS_KEK_PREVIOUS` | same format, normally unset | secrets | Set only during a KEK rotation window: at boot, stored keys that fail under `SECRETS_KEK` are unwrapped with this and re-wrapped under the new KEK. Unset it once a boot has completed with both present. |
| `POSTGRES_USER` | `herd` | postgres, all backend services | Database owner. |
| `POSTGRES_PASSWORD` | strong password | postgres, all backend services | Database password. |
| `POSTGRES_DB` | `herd` | postgres, all backend services | Database name. |
| `POSTGRES_PORT` | `5433` | docker-compose host binding | Host port Postgres is published on, bound to `127.0.0.1` only (`docker-compose.yml`, issue #708; the address takes no variable). Not read by any service; they reach Postgres on the compose network at `postgres:5432`. The Makefile reads it like `HERD_GATEWAY_BIND` (environment first, else the last line of `.env`) for the gate's Postgres-live phase DSN, and `make stack-up` sets it to `STACK_PORT_BASE` + 5433 (see `HERD_GATEWAY_HTTP_PORT`). |

## Database connection pool

Read by every database service (auth, inventory, reservations, cabling, acl, execution, ai-orchestrator, user-profile, notifications, integration, secrets; not config) through `HerdBaseSettings` and passed to `herd_common.database.make_database` (issue #1352). `docker-compose.yml` passes all three to each of the eleven.

| Variable | Default | Purpose |
|---|---|---|
| `DB_POOL_SIZE` | `5` | Connections a service process keeps open in its pool. At least 1. |
| `DB_MAX_OVERFLOW` | `10` | Extra connections a process may open beyond `DB_POOL_SIZE` under load, closed again when returned. At least 0. |
| `DB_POOL_PRE_PING` | `true` | Test a pooled connection with a round trip before handing it out, so a connection that died in a Postgres restart is replaced instead of failing one request. |

The budget: one service process opens at most `DB_POOL_SIZE + DB_MAX_OVERFLOW` connections, so the eleven database services open at most 11 x (5 + 10) = 165 with the defaults, which are SQLAlchemy's own pool defaults made explicit. The compose `postgres` service runs with `-c max_connections=200`, which leaves 200 - 165 = 35 for psql sessions, `make migrate`, and the Postgres-live test suites. Each extra execution replica (`EXECUTION_POLLER_ONLY=true`) adds another 15. Raising either variable on all eleven services by one adds 11. SQLite URLs (the services' unit tests) take only `DB_POOL_PRE_PING`: SQLAlchemy chooses their pool, and the in-memory one refuses size arguments. `tests/unit/test_compose_capacity.py` fails when the compose defaults add up to more than `max_connections`, and when this paragraph or docs/OPERATIONS.md stops stating the arithmetic the compose defaults give.

## Schema upgrade at start

Read by every database service (auth, inventory, reservations, cabling, acl, execution, ai-orchestrator, user-profile, notifications, integration, secrets; not config) through `HerdBaseSettings` and passed to `herd_common.schema_init.create_all_and_stamp` as `migrate` by each service's lifespan (issue #1349). `docker-compose.yml` passes the one variable to each of the eleven, so a value in `.env` applies to all of them; to set it for one service only, give that service the value in a compose file of your own ([OPERATIONS.md](OPERATIONS.md#upgrade-path) says how).

| Variable | Default | Purpose |
|---|---|---|
| `DB_MIGRATE_ON_START` | `true` | On start, before the service answers any request, bring its schema to the build's Alembic head (`alembic upgrade head` through its own `migrations/env.py`, under a Postgres advisory lock per schema), and refuse to start on a schema stamped at a revision the build's chain does not contain (a newer release migrated it) or when the chain cannot be read. A failed upgrade stops the service, its schema left at the old revision. During an upgrade a service holds two connections beyond its pool. `false` is for operators who run migrations themselves (`make migrate`): startup then never changes a stamped schema and only warns, about a schema behind the head or one stamped by a newer build, as before issue #1349. A fresh schema is created and stamped either way. See [OPERATIONS.md](OPERATIONS.md#upgrade-path). |

## Request body limit

Read by every service, config included (issue #1466), the same way everywhere: ASCII decimal digits, surrounding whitespace ignored, at least 65536 (`MIN_MAX_REQUEST_BODY_BYTES`); a sign, a decimal point, an exponent, or an underscore is refused. The eleven `herd_common` services read it through `HerdBaseSettings` and refuse to start on a value they refuse (a number in `config.json` is held to the same floor); config reads it in `services/config/app/request_limits.py`, where such a value logs a warning and is the default. Config reads only its environment: a `MAX_REQUEST_BODY_BYTES` key written into `config.json` by hand reaches the other services but not config. `docker-compose.yml` passes it to all twelve.

| Variable | Default | Purpose |
|---|---|---|
| `MAX_REQUEST_BODY_BYTES` | `262144` (256 KiB; 4194304 before #1484) | The largest request body a route accepts. A body over it is answered 413 (`body_too_large`) before it is parsed, scanned, or authenticated: refused at once when its `Content-Length` says so, or as soon as the bytes received pass it. A route that legitimately takes a large JSON body (a canvas save, a fork canvas or save, an AI commit, a device configuration version, a bulk connection create) accepts this plus 4 MiB, so raising it raises those routes by as much. An upload route accepts this plus the files it bounds itself: `DRIVER_MAX_SIZE_BYTES` for a driver package, `UPLOAD_MAX_FILES` times `UPLOAD_MAX_FILE_BYTES` for AI generate, the base64 length of `VALIDATE_PACKAGE_MAX_BYTES` for execution's package validator, and a fixed 10 MiB for the inventory and cabling bulk imports. A route another service forwards a body to accepts this plus 256 KiB, what the sender adds, and plus 4 MiB more when the sender admitted that body through a large-JSON route (OPS-VALID-10 lists every marked route). |

The default bounds every route that is not marked: what any caller, signed in or not, can make such a route parse. Canvases and the other large JSON bodies ride the 4 MiB large-JSON allowance on top of it: a canvas in the shape the editor saves takes about 520 bytes a device and 460 a link, so 1,000 devices and 4,000 links are about 2.4 MB, and the canvas routes' limit at the defaults holds about 1,880 devices with four links each. Raise the setting on every service together if your canvases are larger: a reservation's fork canvas and fork save pass the canvas from reservations to cabling, so a lower limit anywhere on that path refuses it there. The `/api/v1` facade forwards only a reservation create, to reservations. The gateway itself sets no body limit. An operator who set `MAX_REQUEST_BODY_BYTES=4194304` explicitly keeps 4 MiB on every route, gaining nothing, and the large-JSON routes then take 8 MiB and the routes they forward to 8.25 MiB; remove an explicit 4194304 to take the new default.

## Superadmin seed (first-run only)

Read once at startup to create the seeded superadmin. Ignored on subsequent restarts; changing them post-seed does nothing.

| Variable | Purpose |
|---|---|
| `SUPERADMIN_EMAIL` | Email for the seeded superadmin, held to the registration email rule (issue #1400): an address `POST /register` accepts, ASCII only once normalized, so not a value without one `@` and not an internationalized mailbox or domain (a punycode `xn--` domain is decoded and refused too). One exception (owner option C): an ASCII address on a reserved or dotless domain, which registration refuses, is accepted when the part before the `@` is one registration accepts and the domain is made of ASCII host-name labels (letters, digits, and hyphens, 1 to 63 characters each, no hyphen first or last and none in both the third and fourth places, so no `xn--` label, no empty label, no trailing dot, the last character a letter, so `admin@server01` is refused) and is `localhost`, `local`, `test`, `invalid`, `onion`, or `arpa`, a name ending in one of those after a dot, or a name with no dot: `admin@corp.local`, `admin@lab.test`, and `admin@localhost` seed the superadmin; `admin@corp.local.`, `"admin"@corp.local`, and `admin@[192.0.2.1]` do not. Surrounding white space is trimmed. The account stores the address as registration stores it: the domain in lower case, a fullwidth domain letter or full stop mapped to ASCII, a role mailbox name such as `Postmaster` in lower case, a `Name <address>` form reduced to the address (a display name around a reserved domain is refused). Login compares emails exactly, so when that form differs from the value you set, sign in with the stored form; auth logs one WARNING saying so. A refused value creates no account and logs one ERROR naming the rule, never the value (`SUPERADMIN_EMAIL breaks a registration email rule: ...`, with `reason` `not_an_email` or `not_ascii`), and auth still starts. Fix the value and recreate auth (`docker compose up -d auth`), and the seed tries again. Read only while no superadmin exists. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#no-superadmin-account-after-the-first-boot). |
| `SUPERADMIN_USERNAME` | Username for the seeded superadmin. |
| `SUPERADMIN_PASSWORD` | Password for the seeded superadmin, held to the registration password rules (issue #1450): 8 to 72 characters after surrounding white space is trimmed (counted in characters, not bytes), with no NUL character and nothing that is not valid UTF-8. The trimmed value is the password, and `POST /login` takes it. A value that breaks a rule creates no account and logs one ERROR naming the rule, never the value (`SUPERADMIN_PASSWORD breaks a registration password rule: ...`), and auth still starts. Fix the value and recreate auth (`docker compose up -d auth`, not `docker compose restart`, which keeps the old environment), and the seed tries again. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#no-superadmin-account-after-the-first-boot). |

## Auth

| Variable | Default | Purpose |
|---|---|---|
| `AUTH_ALGORITHM` | `HS256` | JWT signing algorithm: `HS256`, `HS384`, or `HS512`. Any other value, RS* included, is refused at startup with `AUTH_ALGORITHM must be one of HS256, HS384, HS512`, and the config UI refuses to save one. |
| `AUTH_ACCESS_TOKEN_EXPIRE_MINUTES` | `30` | Access token lifetime. |
| `AUTH_REFRESH_TOKEN_EXPIRE_DAYS` | `7` | Refresh token lifetime. |
| `AUTH_LOGIN_MAX_ATTEMPTS` | `60` | Password attempts one source address may make at once: `POST /login` in every mode, and `POST /register` without an admin's access token. Successes count as attempts. The allowance refills evenly over `AUTH_LOGIN_WINDOW_SECONDS` (the defaults: a burst of 60, then one a second); past it the answer is 429 `Too many attempts; try again later` with `Retry-After`, before any password check. The source is the address Traefik saw (the last `X-Forwarded-For` entry). Counts live in the auth process only, so a restart clears them, and several workers or replicas each count separately. A value below 1 falls back to the default with a warning (`services/auth/app/services/login_limits.py`, IAM-LOGIN-7). |
| `AUTH_LOGIN_WINDOW_SECONDS` | `60` | The seconds over which a source's whole `AUTH_LOGIN_MAX_ATTEMPTS` allowance refills. A value below 1 falls back to the default with a warning. |
| `AUTH_PASSWORD_HASH_THREADS` | `0` | Worker threads that run bcrypt for logins and registrations, off the event loop; at most this many checks run at once, and a request waits at most 5 seconds for one before it is answered 503 `Too many password checks in progress; try again shortly` with `Retry-After: 5` (`services/auth/app/services/passwords.py`, IAM-HASH-7). `0` means half the CPUs the auth process can use, at least 1 and at most 4, where the CPUs are its affinity mask lowered to a cgroup CPU quota rounded up (cgroup v2 `cpu.max`, or v1 `cpu.cfs_quota_us` over `cpu.cfs_period_us`; a quota that cannot be read counts as none). A value above those CPUs is lowered to them, with one WARNING (action `password_hash_threads_lowered`) when the pool is first used (the first login or registration, or the startup seed): more bcrypt threads than CPUs add no throughput and crowd the event loop off the CPU. A container under a CPU quota that auth cannot read may set the value explicitly. Each thread takes up to one core while it hashes. |
| `AUTH_METHOD` | `local` | Authentication backend. `local` uses bcrypt-hashed passwords in the HERD database; `ldap` binds against the directory server configured below; `oidc` signs people in through the OpenID Connect provider configured below. Only one is active at a time. Any other value stops auth at startup; the config page's save and first-boot bootstrap refuse it with `AUTH_METHOD must be one of local, ldap, oidc`. |

## LDAP / Active Directory

Only consulted when `AUTH_METHOD=ldap`. When enabled, `/register` returns 409 and
user accounts are provisioned on first successful LDAP bind (no password hash
is stored locally). HERD role and group membership remain managed inside HERD;
Directory group mapping and sync (ADR 0011,
`docs/design/0011-ldap-group-sync.md`, issue #38) is fully delivered, all 6
phases: admin-managed mappings, an on-demand reconcile
(`POST /api/auth/admin/ldap-sync/run`), the opt-in deactivation sweep, a
background interval loop (`LDAP_GROUP_SYNC_ENABLED`) that reconciles on
`LDAP_SYNC_INTERVAL_SECONDS`, and the admin UI (`/admin/ldap-sync`) for
mapping CRUD, sync-now, and run history. The `LDAP_GROUP_*` and
`LDAP_SYNC_*`/`LDAP_DISABLED_FILTER` keys below belong to this feature. Retention (`LDAP_SYNC_RUNS_RETENTION_DAYS`) is
enforced ONLY by the interval loop, never by manual sync-now: the FIRST due
tick after a process starts prunes unconditionally (so a rolling restart
does not wait out a full day with nothing pruned), then at most once per 24
hours after that, checked at each tick boundary (an interval configured
above 24h therefore prunes once per tick, not once per day). A deployment
that runs only manual sync-now and never enables the loop accumulates
`ldap_sync_runs` rows indefinitely; that is a deliberate consequence of
keeping pruning out of the manual path, not an oversight.

| Variable | Default | Purpose |
|---|---|---|
| `LDAP_SERVER_URL` | (empty) | Directory URL, e.g. `ldaps://ad.example.com:636` or `ldap://ad.example.com:389`. |
| `LDAP_BIND_DN` | (empty) | Service-account DN used to search the directory. Leave blank for anonymous search. |
| `LDAP_BIND_PASSWORD` | (empty) | Service-account password. |
| `LDAP_USER_BASE_DN` | (empty) | Search base, e.g. `OU=Users,DC=example,DC=com`. |
| `LDAP_USER_FILTER` | `(sAMAccountName={username})` | Search filter, at most 4096 characters. `{username}` is substituted with the escaped login input; it is the only placeholder, it must appear at least once, it must sit inside an assertion value (`(uid={username})`, never `({username})` or `({username}=x)`), never inside `(!...)`, and every branch of an `(\|...)` that holds it must hold it (`(\|(uid={username})(mail={username}))` is accepted, `(\|(uid={username})(uid=admin))` is not; name in an `(\|...)` only attributes users cannot write for themselves, because a login name that matches two entries is refused, so a user who can set their own `mail` to a colleague's `uid` locks that colleague out); a literal brace is written `{{` or `}}`. A template that breaks any of these, or that ldap3 cannot parse, makes every LDAP login answer 503 and logs the ERROR `ldap_user_filter_invalid` naming the defect, at startup and at each login; auth still starts. Discouraged though accepted: `{username}` in a substring, approximate, or ordering assertion (`(uid={username}*)`, `(uid~={username})`, `(uid>={username})`), which matches more than the named entry: a name it matches to one entry signs in as that entry, with that entry's password, and a name it matches to more than one entry is refused, the safer outcome. Whatever the template, a login name that more than one directory entry matches gets the 401 `Invalid credentials` for every password, nothing is bound as either entry, and auth logs the ERROR `ldap_user_ambiguous` with the count and never the entries (issue #1447); make the filter, or the directory, give one entry per name. A login name that is white space alone is refused (401) before any directory call, since ldap3 strips assertion values and it would turn `(uid=*{username})` into `(uid=*)`. |
| `LDAP_EMAIL_ATTRIBUTE` | `mail` | Directory attribute providing the user's email. Users without this attribute cannot log in. Only a text value counts: a value that is not UTF-8 (a binary attribute), is empty or white space only, holds a control, format, or separator character or a noncharacter, or is longer than 255 characters is ignored with the WARNING `ldap_attribute_not_text`, and the first text value of a multi-valued attribute is used, exactly as the directory gives it. An entry the sweep finds with any email value that is not text holds back the deactivation of the account with that entry's username, or of every account the disabled filter did not prove when the entry's username cannot be read either (an ERROR `ldap_sync_deactivation_held` each pass). |
| `LDAP_USERNAME_ATTRIBUTE` | `sAMAccountName` | Directory attribute used as the HERD username. Only a text value of at most 100 characters counts, as for `LDAP_EMAIL_ATTRIBUTE`; with none, login uses the typed login name (refusing the login when that is not such text either) and group sync skips the member as `missing_username`. Name a text attribute: on Active Directory `sAMAccountName` or `userPrincipalName`, never `objectGUID` or `objectSid`, which are binary, so every member would be skipped and every mapped group would stop changing, and not a display attribute such as `displayName`: a value with an emoji joiner sequence, a direction mark, or a soft hyphen is not text. |
| `LDAP_GROUP_MEMBER_ATTRIBUTE` | `member` | Group entry attribute holding member DNs (Active Directory and `groupOfNames` use `member`; `posixGroup` `memberUid` is out of scope). Consulted by the ADR 0011 group sync. |
| `LDAP_GROUP_NAME_ATTRIBUTE` | `cn` | Group entry attribute cached as a mapping's display name. Consulted by the ADR 0011 group sync. |
| `LDAP_GROUP_SYNC_ENABLED` | `false` | Start the background loop that reconciles directory groups on an interval (ADR 0011 phase 5). Dark by default: admin-managed mappings and on-demand sync-now work regardless of this setting. Also requires `AUTH_METHOD=ldap`. |
| `LDAP_SYNC_INTERVAL_SECONDS` | `3600` | Seconds between interval-triggered reconcile runs. The first tick sleeps one full interval before syncing (no boot-time sync burst on a rolling restart). Values below 60 are clamped to a 60-second floor at loop startup (with a warning) rather than rejected, so a bad tuning value never blocks auth from booting. `GET /admin/ldap-sync/status` and the admin UI report the clamped, effective value, not this raw setting. |
| `LDAP_SYNC_RUNS_RETENTION_DAYS` | `90` | Days to keep `ldap_sync_runs` audit rows. Pruned only by the interval loop (never by manual sync-now): the first due tick after startup prunes unconditionally, then at most once per 24 hours after that, checked at tick boundaries. A `running` row is never pruned regardless of age. |
| `LDAP_SYNC_RUN_STALE_SECONDS` | `7200` | Seconds a `ldap_sync_runs` row may sit at status `running` before the stale-run reaper flips it to `failed` (issue #528). Covers a hard process death mid-run (OOM kill, container crash, power loss) that never reaches the run's finalize step, leaving the row stuck. Reaped at the START of every sync run, whether triggered by the interval loop's tick or by sync-now, and INSIDE the run-serialization lock, so a sync-now-only deployment is covered too and the reap can never fire while a concurrent run holds the slot. Clamped at the point of use (with a warning, never a boot failure) to the larger of 60 seconds and TWICE the effective `LDAP_SYNC_INTERVAL_SECONDS`: the default 7200 is exactly twice the default 3600 interval, and a threshold at or below the interval could otherwise fail a run that is merely slow rather than dead. The admin UI renders a `running` row stale after 30 minutes client-side (`STALE_RUNNING_THRESHOLD_MS` in `frontend/src/api/ldapSync.ts`); that shorter figure is a DISPLAY hint only, deliberately below this backend timer, and it never writes to the row. This reaper is the one that corrects the audit record itself. |
| `LDAP_SYNC_DEACTIVATION_ENABLED` | `false` | Opt-in for the deactivation/reactivation sweep. Independent of group mirroring: enabling mappings alone never deactivates anyone. |
| `LDAP_DISABLED_FILTER` | (empty) | A complete LDAP filter expression (not a value) identifying disabled accounts, e.g. the AD `userAccountControl` lockout-bit filter `(userAccountControl:1.2.840.113556.1.4.803:=2)`. Empty means absence-only detection. |
| `LDAP_SYNC_DEACTIVATION_MAX_PERCENT` | `20` | Circuit-breaker percent term: the sweep aborts, deactivating no one, only when the proven-absent-or-disabled count STRICTLY exceeds this percent of swept users AND the count floor below. Reactivations still apply on abort. |
| `LDAP_SYNC_DEACTIVATION_MIN_COUNT` | `3` | Circuit-breaker count floor (strictly exceeded together with the percent term). Keeps small deployments functional: one leaver in a four-user shop is 25 percent but under the floor, so it deactivates. |
| `LDAP_USE_TLS` | `true` | Require TLS. `ldaps://` URLs negotiate TLS implicitly; plain `ldap://` URLs use STARTTLS when this is true. |
| `LDAP_TLS_VALIDATE` | `true` | Verify the directory server's TLS certificate. The bind transmits the service-account and every user's password, so leave this on: an unvalidated certificate lets an active network attacker MITM the connection and harvest credentials. Set `false` only for a lab directory behind a self-signed cert you cannot pin via `LDAP_CA_CERT`; this logs a startup warning. |
| `LDAP_CA_CERT` | (empty) | Path (inside the container) to a CA bundle to verify the directory server against, e.g. a pinned internal CA. Used when `LDAP_TLS_VALIDATE=true`; when empty the system trust store is used. |

Worked Active Directory example:

```
AUTH_METHOD=ldap
LDAP_SERVER_URL=ldaps://dc01.corp.example.com:636
LDAP_BIND_DN=CN=herd-svc,OU=ServiceAccounts,DC=corp,DC=example,DC=com
LDAP_BIND_PASSWORD=<service account password>
LDAP_USER_BASE_DN=OU=Users,DC=corp,DC=example,DC=com
LDAP_USER_FILTER=(sAMAccountName={username})
LDAP_USE_TLS=true
```

## OpenID Connect single sign-on

These settings belong to OpenID Connect single sign-on (ADR 0016,
`docs/design/0016-oidc-single-sign-on.md`, issue #37), active when `AUTH_METHOD=oidc`.
Set them here or in the config page's OIDC group; `docs/ADMIN_HANDBOOK.md` walks through
registering HERD at the provider. In any other mode, setting these to well-formed values changes
nothing. One carve-out applies in every mode: three of them are validated
when auth loads its settings, and a refused value stops auth from starting, as a
refused `AUTH_ALGORITHM` does. They are `OIDC_ID_TOKEN_ALGORITHM` with a value
outside the list below, and `OIDC_REQUIRE_HTTPS` or
`OIDC_BREAK_GLASS_LOCAL_SUPERADMIN` with a value that is not a boolean. The others
are consulted only when `AUTH_METHOD=oidc`, and incomplete
or invalid values of them in that mode never stop auth from booting: auth logs one
startup warning naming the variables (never their values), and single sign-on
answers unavailable until they are fixed. The config page judges them the same way
before it writes them: in every mode it refuses a value that stops auth, in any of
four settings (`AUTH_METHOD`, `OIDC_ID_TOKEN_ALGORITHM`, and the two booleans), and an
`OIDC_*` text setting whose value is not text, and in OIDC mode a save that would leave single
sign-on unavailable, naming each setting, except that it cannot check
`OIDC_CA_CERT`, a path in the auth container; its first-boot bootstrap copies an
incomplete OIDC configuration, which auth starts with. Once a save through the page has
made `config.json` outrank the environment, an `OIDC_*` value changed here takes effect
only for a setting saved blank. Fixed in code, not settings: discovery
and JWKS cached for 3600 s, a JWKS refetch for an unknown signing key at most once
per 60 s, HTTP timeouts of 5 s to connect and 10 s for each read or write, an
overall deadline of 10 s on each request to the identity provider, and a 60 s
clock-skew leeway on ID tokens (HERD's own access tokens keep 10 s).

| Variable | Default | Purpose |
|---|---|---|
| `OIDC_ISSUER` | (empty) | Issuer URL, exactly the string the identity provider puts in `iss`; its discovery document must name the same issuer byte for byte, so copy it from the `issuer` value of the provider's discovery document (`<issuer>/.well-known/openid-configuration`) exactly, including a trailing slash if it has one. Absolute, printable ASCII, no userinfo (`user:pass@`), no query or fragment, no `..` path segment, https unless `OIDC_REQUIRE_HTTPS=false`. WARNING: every linked account is keyed by this exact string and the provider's `sub`, so changing it (a new provider URL, a tenant move, adding or dropping a trailing slash) makes every single sign-on user's next sign-in an unknown identity whose email their own account holds, refused for everyone at once. Before changing it, follow `docs/OPERATIONS.md`, "Changing the OIDC issuer": a superadmin dry-runs and then runs `POST /api/auth/admin/federated-identities/rewrite-issuer`, then changes this value. If a person's provider reissued their `sub`, the refused sign-in is kept as a relink candidate for a superadmin to confirm and relink (the same runbook). That needs a superadmin session while SSO users are refused: the local superadmin through `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN=true`, a superadmin API token minted beforehand, or a session from before the change; with none of them, set `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN=true` and recreate auth first. The rewrite is only for a provider that keeps each person's `sub`. |
| `OIDC_CLIENT_ID` | (empty) | Client id registered at the identity provider; an ID token's `aud` must contain it. |
| `OIDC_CLIENT_SECRET` | (empty) | Confidential-client secret, sent to the token endpoint with HTTP Basic authentication (`client_secret_basic`). Never logged. |
| `OIDC_REDIRECT_URI` | (empty) | The public callback URL registered at the identity provider: the address users browse to, never derived from request headers. Absolute, printable ASCII, https unless `OIDC_REQUIRE_HTTPS=false`, no userinfo, no query or fragment (not even a bare `?` or `#`), no `..` path segment, path ending in `/oidc/callback` (normally `https://<gateway address>/api/auth/oidc/callback`) and holding only letters, digits, `-`, `.`, `_`, `~`, `/`, and `%`. Both single sign-on cookies take their Path from it: the path minus `/callback`, normally `/api/auth/oidc`. |
| `OIDC_SCOPES` | `openid email profile` | Requested scopes, space separated; must contain `openid`. |
| `OIDC_ID_TOKEN_ALGORITHM` | `RS256` | The one accepted ID-token signing algorithm: `RS256`, `RS384`, `RS512`, `PS256`, `PS384`, `PS512`, `ES256`, `ES384`, or `ES512`. Any other value, `none` and every HS algorithm included, is refused at startup. |
| `OIDC_USERNAME_CLAIM` | `preferred_username` | ID-token claim used as the HERD username when a federated user is first provisioned. |
| `OIDC_EMAIL_CLAIM` | `email` | ID-token claim used as the HERD email when a federated user is first provisioned. |
| `OIDC_PROVIDER_NAME` | `single sign-on` | The login button's text, "Sign in with" followed by this value. |
| `OIDC_REQUIRE_HTTPS` | `true` | Refuse a non-https issuer, discovery endpoint, or redirect URI. Set `false` only for a lab identity provider served over plain HTTP; this logs a startup warning. |
| `OIDC_CA_CERT` | (empty) | Path (inside the container) to a CA bundle to verify the identity provider against, for a private CA. When empty the system trust store is used. A path that is not a file counts as an invalid setting. |
| `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN` | `false` | When true, `POST /login` in single sign-on mode admits an active local superadmin with the right password and refuses every other account; logs a startup warning when true in that mode, and a warning at each such login. When false, every `POST /login` in that mode is refused. |

## Service URLs (internal Docker network)

Read by services that need to call other services. The defaults assume the compose service names.

| Variable | Default | Read by |
|---|---|---|
| `AUTH_SERVICE_URL` | `http://auth:8000` | inventory, acl (forward user JWT to resolve groups), notifications (admin fan-out and contact lookup, see the notifications section) |
| `INVENTORY_SERVICE_URL` | `http://inventory:8000` | reservations, execution, ai-orchestrator, cabling (device-group boundary check), secrets (delete-time hypervisor reference guard, issue #456) |
| `CABLING_SERVICE_URL` | `http://cabling:8000` | execution, ai-orchestrator, reservations (connectivity validation via `/validate/internal`), inventory (device DELETE guard asks `/internal/forks/by-device/{id}` for fork hops and cabled connections, issues #900 and #940) |
| `RESERVATIONS_SERVICE_URL` | `http://reservations:8000` | ai-orchestrator, inventory (apply scheduler checks reservation activity via `/internal/{id}`; the schedule route checks a named `reservation_id` via `/internal/{id}` and `/internal/by-device/{device_id}`, issue #1104), execution (dynamic-resources provision-result callback, `/internal/{id}/provision-result`, ADR 0004), cabling (bulk topology import guard via `/internal/by-topology/{id}`), integration (the `/api/v1` facade proxies to it), notifications (active-user lookup, see the notifications section) |
| `EXECUTION_SERVICE_URL` | `http://execution:8000` | ai-orchestrator, inventory (apply scheduler dispatches configure runs), reservations (utilization report run counts, and the wiring-status / manual-retry proxies) |
| `ACL_SERVICE_URL` | `http://acl:8000` | inventory, execution (carve-out check for non-admin configure on managed devices), secrets (grant checks on the credential store) |
| `USER_PROFILE_SERVICE_URL` | `http://user-profile:8000` | notifications (read prefs via internal endpoint and proxy PUT/GET) |
| `SECRETS_SERVICE_URL` | `http://secrets:8000` | inventory (validate a hypervisor's secret reference at registration/update), execution (resolve a hypervisor's secret value for a dynamic-resources recipe run, ADR 0004), integration (store, read, and remove webhook signing keys, issue #1106) |

If you run a service on a different host or port, update the URL in `.env` or the config UI. Paths should NOT include `/api/<service>` prefix; that's Traefik's prefix, not the app's route.

## Service-to-service timeouts

Issue #1346. acl, notifications, integration, and secrets send every call to a sibling service on one pooled HTTP client per process (`herd_common.internal_client`), opened by the service's lifespan; auth and user-profile call no sibling. Each variable below is the timeout of the calls its row names, which one service makes to one sibling, in seconds, applied to each phase of a call separately: connecting, sending the request, waiting for each read of the answer, and waiting for a free connection in the pool. A zero, negative, or non-numeric value (`nan` and `inf` included) stops the service at startup. The defaults are the values those calls used before the settings existed. A call that used another value keeps it as a named constant beside the call instead of reading a setting: 5 seconds for secrets' ACL and inventory calls, notifications' internal preference, contact, admin-list, and reservation-holder lookups, and the `herd_common.acl` checks. `docker-compose.yml` passes each variable only to the service that reads it. The values come from the one shared `.env`, so when a later conversion gives a second service a setting of the same name, one value will govern both services' calls to that sibling.

| Variable | Default | Read by |
|---|---|---|
| `AUTH_TIMEOUT_SECONDS` | `10` | acl (the caller's group lookups, `GET /groups/user/{id}` and `GET /internal/users/{id}/groups`) |
| `USER_PROFILE_TIMEOUT_SECONDS` | `10` | notifications (`GET` and `PATCH /preferences` as the caller, behind `/notifications/preferences`) |
| `RESERVATIONS_TIMEOUT_SECONDS` | `10` | integration (every `/api/v1` facade forward to reservations; a timeout answers 503) |
| `SECRETS_TIMEOUT_SECONDS` | `10` | integration (storing, reading, and removing webhook signing keys) |

The pool of each process holds at most 100 connections, keeps at most 20 idle, and drops an idle one after 4 seconds, below the 5 second keep-alive timeout every HERD service's uvicorn runs with, so a connection is dropped here before an idle sibling would close it, and a kept connection whose sibling has closed it is dropped before it is reused; the next call opens a new connection. A call whose connection breaks after its request was sent fails with a transport error and is not retried. A call that finds all 100 connections busy waits for one within its timeout and otherwise fails as a timeout. These limits are fixed in `herd_common.internal_client`, not settings.

## Web / CORS / TLS

| Variable | Default | Purpose |
|---|---|---|
| `CORS_ORIGINS` | `""` in code; `https://localhost` at the docker-compose level | Comma-separated origins allowed by every backend's CORS middleware. Each service's `app/config.py` defaults to an empty string; `docker-compose.yml` supplies `${CORS_ORIGINS:-https://localhost}` for every service, so a fresh `.env` (which also sets `CORS_ORIGINS=https://localhost`) gets `https://localhost` in practice. Add your real hostname or IP to enable cross-host access. The config service keeps the value only as a setting it stores for the other services; its own CORS policy allows any origin and never allows credentials. |
| `HERD_GATEWAY_BIND` | unset (every IPv4 interface, `0.0.0.0`) | Host address Traefik publishes its HTTP and HTTPS ports (`HERD_GATEWAY_HTTP_PORT` and `HERD_GATEWAY_HTTPS_PORT`, 80 and 443 by default) on (issue #1256). A compose-level knob, not a Settings field: `docker-compose.yml` interpolates `${HERD_GATEWAY_BIND:-0.0.0.0}` into the two gateway port entries, read from the shell environment or `.env`, and no service reads it. Set it to one IPv4 address (for example the wired NIC of a host that also has wifi) to serve the stack at that address only: `localhost` and every other interface are then refused. The Traefik dashboard stays on `127.0.0.1` (port `HERD_GATEWAY_DASHBOARD_PORT`) whatever the value. The Makefile reads the same value (the environment or command line first, else the last line of `.env` that sets it, in any shape compose reads: `NAME=value`, `NAME: value`, leading white space, `export `, white space around the `=` or `:`) and derives the address its host-side harnesses use: `localhost` for unset, empty, or `0.0.0.0`, otherwise the value as written; the URL is `https://<that address>`, with `:<HERD_GATEWAY_HTTPS_PORT>` appended when that port is not 443; `make gateway-url` prints the result, and it becomes the default of the exported `HERD_BASE_URL` and `E2E_HOST_BASE_URL`. A browser at the bound address warns about the self-signed certificate until it is trusted by hand (FRESH_SETUP.md step 3; see TROUBLESHOOTING.md). |
| `HERD_GATEWAY_HTTP_PORT` | `80` | Host port Traefik's HTTP entry point (container port 80, which only redirects to HTTPS) is published on, on `HERD_GATEWAY_BIND`, by a stack on the default compose files; an extra stack (`make stack-up`) publishes no HTTP port at all (`docker-compose.stack.yml` drops the entry), so this applies to the default stack only. Every host port a stack publishes has a variable like this one (this table, `POSTGRES_PORT`, the NATS and E2E sections), each defaulting to the port it always was, so a second stack can run beside the first on ports of its own. Compose-level, not a Settings field; unset or empty means the default. The gateway ports guard (`make up`, `make stack-up`, the gate) refuses while another compose project publishes this port or `HERD_GATEWAY_HTTPS_PORT`. Traefik's redirect names the HTTPS entry point, so on a stack with a non-default HTTPS port it sends `http://<host>:<this port>/` to `https://<host>/` on port 443, another stack; address such a stack by its HTTPS URL. `make stack-up STACK=<project> STACK_PORT_BASE=<base>` sets this (base+80, reserved and checked by the gateway ports guard, not published) and every other port variable to `STACK_PORT_BASE` plus its default (docs/specs/DEVELOPMENT.md, "A second stack"); `STACK` and `STACK_PORT_BASE` are `make` variables, not stack settings; either one given in any form, even empty, while `STACK` is blank stops make, so an `export STACK=` in a shell profile stops plain `make up` until it is removed. |
| `HERD_GATEWAY_HTTPS_PORT` | `443` | Host port Traefik's HTTPS entry point (container port 443) is published on, on `HERD_GATEWAY_BIND`. The Makefile reads it like `HERD_GATEWAY_BIND` and appends `:<port>` to the gateway URL when it is not 443, so `make gateway-url`, `HERD_BASE_URL`, `E2E_HOST_BASE_URL`, the gate's health wait, the OIDC redirect URI the gate's OIDC phase sets, and the guard's messages follow it. The OIDC test lab (`infra/oidc-test/dex.yaml`) registers the callback on 443 and on each extra-stack HTTPS port (10443, 20443, 30443, 40443, 50443), so its sign-in refuses a stack on any other HTTPS port (`Unregistered redirect_uri`). List the resulting origin in `CORS_ORIGINS` (`make stack-up` does that for its stack). |
| `HERD_GATEWAY_DASHBOARD_PORT` | `8080` | Host port of the Traefik dashboard (container port 8080, unauthenticated), always on `127.0.0.1` (issue #708). |

TLS is handled by Traefik with certs in `infra/traefik/certs/`; there is no env var for cert paths. `make certs` generates them and reads `HERD_GATEWAY_BIND` for the certificate's names; `CERT_SANS` and `CERT_FORCE` are `make` variables, not stack settings. See [OPERATIONS.md](OPERATIONS.md#tls-certificate-rotation).

## NATS

| Variable | Default | Purpose |
|---|---|---|
| `NATS_URL` | `nats://nats:4222` | Connection string. Absence is non-fatal at startup: the first connect gives up after five retries two seconds apart (`herd_common.jetstream.connect_nats`, issue #1083, a module constant rather than a knob), the service logs a warning and runs without event-driven features. Reservations and execution then stay without NATS until they are restarted; notifications and integration keep retrying in the background (1 second, doubling up to 60 seconds, issue #1350) and start their consumers once the connect succeeds. A connection established at startup reconnects without limit after a broker restart. |
| `NATS_STREAM_MAX_AGE_SECONDS` | `604800` (7 days) | JetStream retention cap (issue #620), applied via `herd_common.jetstream.ensure_stream` to `HERD_RESERVATIONS`, `HERD_HEALTH`, and `HERD_DLQ`. Read by the reservations and execution services (each applies it to the streams it owns). 0 disables the cap. Only matters where JetStream state is durable (`make prod`, the `nats-data` volume); under `make up` and the gate stack every stream starts empty on each recreate regardless of this setting. See [OPERATIONS.md](OPERATIONS.md#jetstream-durability). |
| `NATS_NAK_BACKOFF_SECONDS` | `1,5,15,60,120` | Comma-separated seconds; the NAK-delay schedule a transient-error redelivery passes to `msg.nak(delay=...)` (issue #895). Read identically by execution, notifications, and integration (their durable consumers' shared knob); delivery *n* failing gets `schedule[n-1]`, clamped to the last entry past the schedule's length. Replaces the pre-#895 `ConsumerConfig.backoff` list, which JetStream silently used to replace the server-side `ack_wait` with `backoff[0]` (measured 1s against nats-server 2.10.29) and which only ever timed ack-timeout redeliveries, never a NAK, so a bare `msg.nak()` redelivered immediately regardless of it. `docker-compose.override.yml` (dev/test only) pins a short schedule (`0,1,1,1,1`) so the affected integration test finishes quickly; `make prod` uses the production default above. Each service validates every entry as a non-negative integer at Settings load and refuses to boot on a malformed value. |
| `HERD_NATS_PORT` | `4222` | Host port the NATS client port (container port 4222, no authentication) is published on, always on `127.0.0.1`. Compose-level, not a Settings field: the services reach NATS at `NATS_URL` on the compose network. The Makefile reads it like `HERD_GATEWAY_BIND` and exports `NATS_URL_HOST` (see the E2E test runner section) from it. |
| `HERD_NATS_MONITOR_PORT` | `8222` | Host port of NATS monitoring (container port 8222, unauthenticated), always on `127.0.0.1`. |
| `NATS_ACK_WAIT_SECONDS` | `30` | Integer seconds; the `ack_wait` of every durable pull consumer (issue #944): execution's `execution-consumer`, notifications' two durables, and integration's two webhook durables, read identically by the three services. The in-progress heartbeat (`herd_common.jetstream.keep_messages_alive`) runs at HALF of it, derived in one place (`heartbeat_interval`), so a handler that outlasts `ack_wait` is never redelivered while it runs; a crashed consumer stops heartbeating and the message correctly redelivers after `ack_wait`. `ensure_consumer` applies a changed value to an existing durable on restart. `docker-compose.override.yml` (dev/test only) pins `4` for integration ONLY, so `tests/integration/test_webhook_slow_receiver_live.py` can hold a webhook fan-out open past it inside the 30 s test cap; `make prod` and the other two services keep 30. Each service refuses to boot below 2 seconds at Settings load. |

## Logging

| Variable | Default | Purpose |
|---|---|---|
| `LOG_LEVEL` | `INFO` | One of `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`. Per-service. The config service does not read it: it logs plain text, WARNING and higher only. |

## Config service

The config page login password is set by `CONFIG_ADMIN_PASSWORD`; there is no longer a
hardcoded default. Config service auth is separate from HERD JWT.

The dev, gate, and CI stacks load `docker-compose.override.yml`, which passes
`${CONFIG_ADMIN_PASSWORD:-admin123!}`: unset or empty gives those stacks the documented
test password, and a value in `.env` or the environment wins. `make prod` does not load
the override. The variable is read only when the auth file does not exist yet (first
use), so changing it on an existing `herd-config` volume has no effect until
`config_auth.json` is removed from that volume.

Compose interpolates the value and the e2e suite reads `.env` itself, and the two parse
differently: in `.env`, single-quote a value that contains `$`, and do not use ` #` or
leading or trailing spaces. A value that the two read differently makes the e2e seeding
login fail. The same limit applies to `SUPERADMIN_PASSWORD`.

The config page saves only the settings its schema lists (`GET /api/config/schema`): a save
naming any other key is refused with 422 and writes nothing. A key you place in
`config.json` by hand outside the schema is not shown in the editor and is carried over
unchanged by the next save; edit or remove it by hand. The exception is a key that is a
second spelling of a schema setting (the same name in another case, such as
`auth_method`, or the name the services rename a setting to, such as `SECRET_KEY`): while
the file holds one, the editor does not load and every save is refused until it is
removed (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md#the-config-page-says-a-setting-is-also-in-configjson-under-another-name)).

| Variable | Default | Purpose |
| --- | --- | --- |
| `CONFIG_ADMIN_PASSWORD` | random per deploy | The config-page login password (`services/config/app/config_store.py`). When set, that value is the password and the config write/apply surface is unlocked. When unset, a random password is generated on first boot and logged once at WARNING (read it from the config container logs); the write and apply endpoints return 403 until you log in and change the password. The logged password stays a valid config login until it is changed, so set this variable or change the password promptly, and treat the config container's log as sensitive until then. Never a source-visible constant. A value holding a byte that is not UTF-8 is refused: no password is stored, every config login fails, and each `/status` read and login attempt logs the fixed ERROR `CONFIG_ADMIN_PASSWORD is not valid UTF-8 text, so it cannot be the config password; no auth file written, login refused` (never the value) until you fix it. |
| `CONFIG_SESSION_SECRET` | random per process | HMAC key that signs and verifies the short-lived config-session token issued after config login (`services/config/app/auth.py`). If unset, a random secret is generated at process start, so sessions do not survive a config-service restart. Set it to a strong shared value only when you run multiple config replicas and need a session to verify across them. It is never a source-visible constant. |
| `CONFIG_LOGIN_MAX_ATTEMPTS` | `20` | Failed config-page logins, from any mix of source addresses within `CONFIG_LOGIN_LOCKOUT_SECONDS`, after which every login is refused with 429 and `Retry-After` for `CONFIG_LOGIN_LOCKOUT_SECONDS` (`services/config/app/login_limits.py`). Separately, each source address waits after its third consecutive failure: 1 second, doubling to a cap of 60 seconds (fixed in code). A successful login clears both counts. Counts live in the config process only, so a restart clears them. A value that is not a positive integer falls back to the default with a warning. |
| `CONFIG_LOGIN_LOCKOUT_SECONDS` | `300` | The window over which `CONFIG_LOGIN_MAX_ATTEMPTS` counts failures, and how long every login waits once it is reached. |

## Restarter

The `restarter` container (`infra/restarter/`, ADR 0017) restarts the services that read `config.json` when the config page's Save and Restart asks. It has no `.env` setting: compose sets its one variable.

| Variable | Default | Purpose |
| --- | --- | --- |
| `HERD_COMPOSE_PROJECT` | set by compose to `COMPOSE_PROJECT_NAME` | The compose project whose containers a restart may touch. Compose refuses to render the file when the project name is empty, and the restarter refuses a restart, making no Docker request, when the variable is unset or blank. Not read from `.env`; `-p <name>` or `COMPOSE_PROJECT_NAME` chooses it. |

## AI orchestrator

The orchestrator supports two backends via `AI_PROVIDER`: `anthropic` (the AsyncAnthropic SDK, against either the hosted Anthropic API with `AI_API_KEY`, or a local Anthropic-compatible endpoint via `AI_BASE_URL` with no key) and `openai_compat` (the AsyncOpenAI SDK against any compatible chat-completions endpoint, including vLLM, Ollama, LM Studio, OpenAI proper, and Azure OpenAI). Seven AI routes gate on `ai_is_configured()` and return 503 when the active provider is not configured (generate, the buffered and streaming reservation assistant, suggest-identity, recipe draft and refine, and the two purpose-classification routes): `anthropic` is configured when either `AI_API_KEY` or `AI_BASE_URL` is set; `openai_compat` needs `AI_BASE_URL`.

| Variable | Default | Purpose |
|---|---|---|
| `AI_PROVIDER` | `anthropic` | Backend selector: `anthropic` or `openai_compat`. |
| `AI_BASE_URL` | (empty) | Endpoint URL for a non-hosted backend. For `openai_compat`, include the `/v1` suffix, e.g. `http://vllm:8000/v1`. For `anthropic` pointed at a local Anthropic-compatible endpoint (e.g. a vLLM serving `/v1/messages`), use the server ROOT with no `/v1` suffix (the Anthropic SDK appends `/v1/messages` itself). Leave blank for the hosted Anthropic API. |
| `AI_API_KEY` | (empty) | API key for the hosted Anthropic API. Leave blank for a local server (vLLM, Ollama, LM Studio) that ignores auth: the orchestrator sends an `EMPTY` placeholder when this is blank, for both `openai_compat` and `anthropic` pointed at a local `AI_BASE_URL`. |
| `ANTHROPIC_API_KEY` | (empty) | Deprecated and never honored (issue #339). It is read only so the orchestrator can log a startup warning when it is set while `AI_API_KEY` is blank, instead of leaving AI features silently disabled. Set `AI_API_KEY`. |
| `AI_MODEL` | `claude-sonnet-4-6` | Model identifier passed to the provider. Format is provider-specific: `claude-*` for `anthropic`; provider-and-deployment-specific for `openai_compat` (e.g. `Qwen/Qwen3-35B-Instruct` on vLLM, `gpt-4o-mini` on OpenAI proper). |
| `AI_MAX_TOKENS` | `4096` | Per-call token cap. |
| `AI_GENERATE_MAX_REPAIRS` | `2` | Bounded auto-repair for topology generation: how many times `/api/ai/generate` re-prompts the model after a repairable proposal-validation failure (unknown template, over-count, duplicate role, dangling edge role, element_to_element edge, self-loop edge, duplicate device-to-device edge) before giving up. `0` disables repair, so the first repairable mistake fails the request immediately. Range 0-5. See [AI_GENERATE.md](AI_GENERATE.md). |
| `AI_DAILY_TOKEN_QUOTA` | `0` | Per-user daily budget of AI tokens (input + output) across all AI features (topology generation, the reservation assistant on both transports, template-identity suggestions, recipe drafting and refining, and both purpose-classification routes). `0` (default) disables enforcement and writes no usage rows, so behavior is unchanged until an operator opts in. When positive, a caller whose accumulated tokens for the current UTC day already meet or exceed this value is rejected with HTTP 429 and a `{limit, used, remaining, reset_at}` body, without calling the provider; the boundary call that crosses the limit is allowed and the next one is blocked. Counts reset implicitly on the UTC day boundary. Provider-reported usage is used when present, with a chars/4 estimate as a fallback. A request that ends in an error after reaching the provider (a generation whose repairs ran out, a rolled-back assistant turn, a failed recipe or classification run) books the provider-reported tokens it spent, with no estimate (issue #1034). `GET /api/ai/quota` returns the caller's current usage. |
| `AI_TLS_VERIFY` | `true` | Verify the TLS certificate of `AI_BASE_URL`. Set `false` only for an endpoint behind a self-signed certificate (e.g. an on-prem vLLM server); the connection otherwise fails certificate verification before auth. Applies whenever `AI_BASE_URL` is set, including `anthropic` pointed at a local Anthropic-compatible endpoint. Prefer `AI_CA_CERT` over this for a known on-prem endpoint. |
| `AI_CA_CERT` | (empty) | Path (inside the container) to a CA bundle to verify `AI_BASE_URL` against, e.g. a pinned self-signed on-prem certificate. Takes precedence over `AI_TLS_VERIFY`: verification stays on and fails closed, which is preferable to disabling verification. Mount the cert into the orchestrator container (see `docker-compose.yml`) and set this to its in-container path. Applies whenever `AI_BASE_URL` is set. |
| `UPLOAD_MAX_FILE_BYTES` | `5242880` (5 MB) | Per-file cap for AI reference uploads. |
| `UPLOAD_MAX_FILES` | `5` | Max files per AI request. |
| `UPLOAD_MAX_EXTRACTED_CHARS` | `80000` | Aggregate text extracted from all files; per-file `truncated` flag appears in the response. |
| `ASSISTANT_MAX_TOOL_ITERATIONS` | `8` | Reservation assistant tool-use loop cap. On hit, one final call without tools forces a graceful answer. |
| `ASSISTANT_TOOL_RESULT_CHAR_CAP` | `8000` | Per-tool-result truncation ceiling. Larger payloads are clipped with a `[truncated: N chars omitted]` marker before reaching the model. |
| `ASSISTANT_OVERALL_DEADLINE_S` | `90.0` | Hard deadline for the reservation assistant route. 504 above this. |
| `ASSISTANT_PER_CALL_TIMEOUT_S` | `20.0` | Per-call timeout inside the assistant loop. 502 above this. |
| `AI_WRITE_TOOLS_ENABLED` | `false` | Expose the iter-3 write tools (propose_config_change, schedule_config_apply) to the reservation assistant. The tools always default to dry_run=true and route through the existing inventory schedule endpoint with full ACL gating; even with the flag on, no real apply runs without a user confirming the dry-run transcript via the UI. |
| `AI_RECIPE_AUTHORING_ENABLED` | `false` | Expose the admin-only recipe-drafting endpoints (`/api/ai/recipes/draft`, `/refine`, and the draft GET; ADR 0005, issue #28). Default off because the feature asks an LLM to draft code that will run against lab infrastructure after admin approval; enforcement is at the route boundary (403 with a pinned detail), not just absence from docs. Drafts are validated through execution's sandboxed validate-package endpoint and are never uploaded by the AI; upload stays the admin's explicit action. `GET /api/ai/status` reports the flag as `recipe_authoring` for conditional UI. |
| `AI_RECIPE_MAX_ATTEMPTS` | `3` | Bounded auto-repair for recipe drafting: total model attempts (initial draft plus repair rounds fed the validator's report) one draft or refine request may spend. The tokens of every attempt it spent are metered against `AI_DAILY_TOKEN_QUOTA`, whether the request succeeds or fails (issue #1034). |
| `AI_RESOLVER_CANDIDATES_PER_TEMPLATE` | `8` | How many AVAILABLE devices per proposed template the topology generator's cabling-aware resolver considers before choosing one per role. The resolver fetches at least as many devices as that template has roles, so this only ever widens the search; the extra candidates are what let it pick a combination the cabling graph can connect instead of the first N listed. Raise it for a sparsely cabled lab, where the reachable combination may be several devices down the list; each extra candidate costs more pathfind pairs (worst case quadratic in this value, per edge). Accepted range 1 to 50; a value outside it fails startup. See `docs/AI_GENERATE.md`. |
| `AI_RESOLVER_MAX_SEARCH_STEPS` | `5000` | Hard ceiling on candidate trials in the resolver's backtracking search, so a pathological proposal cannot make one request run unboundedly. On exhaustion the request fails with the same structured 422 an unconnectable proposal gets, naming the edges the search could not satisfy, rather than returning a partial or flagged topology. Must be at least 1. |
| `AI_PURPOSE_CLASSIFICATION_ENABLED` | `false` | Expose the lab-purpose-classification endpoints (`POST /api/ai/classify-purpose/preview`, user JWT; `POST /api/ai/internal/classify-purpose`, X-Internal-Token; issue #646 phase 2, ADR 0013 points 8-11). Default off; enforcement is at the route boundary (403 with the structured detail `{"error": "purpose_classification_disabled", "message": "Purpose classification is disabled"}` since issue #706), not just absence from docs, mirroring `AI_RECIPE_AUTHORING_ENABLED`. `GET /api/ai/status` reports the flag (folded with the provider being configured) as `purpose_classification` for conditional UI. See `docs/AI_PURPOSE_CLASSIFICATION.md`. |
| `AI_PURPOSE_INCLUDE_TRANSCRIPTS` | `true` | Whether the end-of-reservation classifier pass includes the reservation assistant's own transcripts for that reservation as a signal. Privacy note (ADR 0013 point 11): those transcripts were already sent to the configured AI provider once when the user chatted; this resends them, to the same provider, alongside the reservation's structured metadata. A deployment that must not resend user text sets this `false`; the creation-pass preview endpoint never uses transcripts regardless (no reservation exists yet). |
| `AI_DOCS_MANUAL_ENABLED` | `true` | Whether the built-in `herd-manual` documentation source is available to the assistant's `search_docs` and `read_doc` tools (ADR 0015, issue #31). The pages are copied into the ai-orchestrator image from `docs/manual/` and bind-mounted from the checkout under `make up`. Set `false` to remove the source; with no source enabled at all, the two tools are not advertised and are refused at the dispatch boundary. |
| `AI_DOCS_CORPUS_DIRS` | (empty) | Comma-separated `name=/absolute/path` entries, each a directory of `.md`, `.txt`, or `.html` files mounted into the ai-orchestrator container and exposed as one documentation source. A malformed entry, a missing directory, or an unreadable one is logged once at startup and skipped, never fatal. Names are lowercase (`a-z0-9`, `_`, `-`); `web` is reserved. |
| `AI_DOCS_WEB_ENABLED` | `false` | Whether `read_doc(source="web", path=<url>)` may fetch an allowlisted documentation URL. Default off, and enforced at the dispatch boundary rather than only by omitting the capability from the tool description, so a model that emits the call by name still fetches nothing. Requires `AI_DOCS_WEB_ALLOWED_PREFIXES`; with the flag on and no prefixes, nothing is fetchable. |
| `AI_DOCS_WEB_ALLOWED_PREFIXES` | (empty) | Comma-separated `https://` URL prefixes the web source may fetch. Each is normalized (lowercase host, no query) and matched as a plain string prefix; a prefix or a requested URL carrying userinfo (a user name or password) is refused rather than normalized, so end every prefix with `/`: `https://docs.example.com/frr/` admits `.../frr/routing.html` but not `.../frr-evil/`. Every address the host resolves to must be public (loopback, private, link-local, multicast, unspecified, reserved, and IPv4-mapped forms are refused), at most 3 redirects are followed with each hop re-checked the same way, and the response must be `text/html`, `text/plain`, or `text/markdown`. |
| `AI_DOCS_WEB_MAX_BYTES` | `524288` | Hard cap on the bytes read from one web documentation response before the body is cut. The converted text is then windowed under the per-tool result cap like any other tool result. |
| `AI_DOCS_INDEX_TTL_SECONDS` | `600` | How long a corpus index is reused before it is rebuilt on the next lookup. An operator can update a mounted corpus and see the change within this window without restarting the service; lower it for a corpus that changes often, raise it for a large static one. |
| `ASSISTANT_CONVERSATION_TTL_HOURS` | `24` | Multi-turn assistant conversations idle past this are deleted by the hourly sweeper, including the persisted question text in `assistant_messages.content_blocks` (issue #338). Reopening a reservation modal within TTL resumes the prior thread via sessionStorage. Must be a positive integer; `0` or a negative value is rejected at startup rather than treated as "expire immediately". Exemption (issue #1039): while `AI_PURPOSE_CLASSIFICATION_ENABLED` and `AI_PURPOSE_INCLUDE_TRANSCRIPTS` are both on, an idle conversation is kept when its reservation is not terminal, or is terminal with its purpose classification still pending, so the end-of-reservation classifier can read the transcript; an unanswerable reservation lookup keeps it too. See [AI_PURPOSE_CLASSIFICATION.md](AI_PURPOSE_CLASSIFICATION.md). |
| `ASSISTANT_MAX_TURNS` | `40` | Hard cap on total messages (user + assistant + tool_result) per conversation, counting the position-0 seed message. When exceeded, the oldest user+assistant pair drops; the seed itself is pinned and never evicted. |
| `ASSISTANT_HISTORY_TOKEN_BUDGET` | `60000` | Approximate input-token budget per conversation (chars/4 estimate, no tokenizer dependency). When exceeded, eviction runs to bring history back under the budget. |
| `ASSISTANT_SWEEPER_INTERVAL_SECONDS` | `3600` | Background sweeper interval. Each cycle deletes conversations older than the TTL. |

### Database (multi-turn assistant)

The orchestrator gained its first DB-backed feature in the multi-turn chat work; it persists conversations + messages in the `ai_orchestrator` schema in the shared Postgres. The schema is created by `infra/postgres/init.sql` on a fresh install and managed by Alembic at `services/ai-orchestrator/migrations/`. Run `make migrate-ai-orchestrator` (or `make migrate`) to apply pending revisions.

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite+aiosqlite:///:memory:` | Async Postgres URL, e.g. `postgresql+asyncpg://herd:...@postgres:5432/herd`. The in-code default is an in-memory SQLite URL (used by the service's own unit tests); docker-compose always supplies a real Postgres URL for the running stack. |
| `DB_SCHEMA` | `ai_orchestrator` | Per-service schema for the orchestrator's tables. |

### Switching to a local LLM via vLLM

vLLM exposes an OpenAI-compatible server at `http://<host>:8000/v1` by default. To point HERD at it, set:

```env
AI_PROVIDER=openai_compat
AI_BASE_URL=http://vllm:8000/v1
AI_API_KEY=EMPTY
AI_MODEL=Qwen/Qwen3-35B-Instruct
```

Tool-use support (which both `/generate` and the reservation assistant require) is OFF in vLLM by default. Launch the server with:

```bash
--enable-auto-tool-choice --tool-call-parser hermes
```

The exact parser name depends on the model family and your vLLM version (Hermes-style works for Qwen3; some vLLM releases ship a model-specific `qwen3` parser; consult your vLLM docs). Without these flags the model emits tool-call-shaped text and vLLM returns it as a plain string, the orchestrator sees `stop_reason="end_turn"` with no tool block, and the loop exits with whatever free-form output the model produced.

If the vLLM server terminates TLS with a self-signed certificate (common for an on-prem deployment reached over HTTPS), you have two options. Preferred: pin the certificate. Fetch it (`openssl s_client -connect <host>:8000 </dev/null 2>/dev/null | openssl x509 > server-ca.pem`), mount it into the orchestrator container, and set `AI_CA_CERT` to its in-container path; verification stays on and fails closed. The cert's SAN must cover the host in `AI_BASE_URL` (IP or DNS name) or verification fails on a hostname mismatch. Quicker but less safe: set `AI_TLS_VERIFY=false` to skip verification entirely. Without one of these the orchestrator's HTTP client rejects the certificate and the call fails with a connection error before the request is sent. Leave both at their defaults for endpoints with a CA-signed certificate or plain-HTTP local servers.

### Switching to Ollama, LM Studio, OpenAI, or Azure OpenAI

Same shape, different `AI_BASE_URL`:

- **Ollama**: `http://ollama:11434/v1` (Ollama added an OpenAI-compatible surface in 0.1.30+).
- **LM Studio**: `http://lm-studio:1234/v1`.
- **OpenAI proper**: set `AI_BASE_URL=https://api.openai.com/v1` and `AI_API_KEY=sk-...`. `openai_compat` requires `AI_BASE_URL`: with it blank the provider counts as unconfigured and every gated route answers 503.
- **Azure OpenAI**: use the deployment-specific URL and set `AI_API_KEY` to your Azure key.

## Cabling service

| Variable | Default | Purpose |
|---|---|---|
| `ENFORCE_DEVICE_GROUP_BOUNDARIES` | `true` | When true, `POST /api/cabling/connections` rejects (422) a connection whose two devices belong to device groups that share none, keeping lab boundaries hard rather than advisory. Shared infrastructure (an L1/L2 switch bridging labs) is allowed by adding that switch to every lab group it serves. Enforced at create time only; existing connections are never re-validated. A device in no group is always cable-able. Set `false` to allow cross-lab cabling (e.g. a federated deployment). |

## Execution service

| Variable | Default | Purpose |
|---|---|---|
| `EXECUTION_TIMEOUT_SECONDS` | `30` | Subprocess timeout for a driver method call (non-status). |
| `STATUS_CHECK_TIMEOUT_SECONDS` | `10` | Shorter timeout for the `status` method. |
| `RECIPE_TIMEOUT_SECONDS` | `300` | Wall-clock subprocess timeout for a `Hypervisor`-connection-type recipe's `login`/`create_instance`/`destroy_instance`/`logout` calls, run by the NATS consumer's dynamic-resources create and teardown flows (ADR 0004, issue #32), not `POST /execution/execute`. Longer than `EXECUTION_TIMEOUT_SECONDS` because a hypervisor create or destroy can take minutes; `DRIVER_RLIMIT_CPU_SECONDS` still applies unchanged, since waiting on a remote API is not CPU time. |
  | `VALIDATE_PACKAGE_MAX_BYTES` | `10485760` | Size cap on the decoded archive accepted by the internal `POST /internal/validate-package` endpoint (ADR 0005, issue #28), which validates unapproved AI-drafted recipe packages without loading them as drivers. Matches inventory's `DRIVER_MAX_SIZE_BYTES` default. |
| `VALIDATE_DRY_RUN_TIMEOUT_SECONDS` | `10` | Per-method wall-clock timeout for the validate-package endpoint's sandboxed dry-run lifecycle. Dry-run methods simulate and return without wire I/O, so they get a status-check-style timeout, not `RECIPE_TIMEOUT_SECONDS`. |
| `DRIVER_CACHE_PATH` | `/data/driver-cache` | Local driver cache path. Volume-backed. |
| `DRIVER_RLIMIT_AS_BYTES` | `268435456` | POSIX `RLIMIT_AS` (address space) for the driver subprocess, in bytes; 256 MB default. `0` disables. Raise or disable for numpy/pandas/BLAS drivers, which reserve large virtual address space. |
| `DRIVER_RLIMIT_CPU_SECONDS` | `60` | POSIX `RLIMIT_CPU` for the driver subprocess, in seconds. `0` disables. |
| `DRIVER_RLIMIT_NOFILE` | `256` | POSIX `RLIMIT_NOFILE` (open files) for the driver subprocess. `0` disables. |
| `DRIVER_RLIMIT_NPROC` | `0` | POSIX `RLIMIT_NPROC` for the driver subprocess; `0` (the default since issue #1747) leaves it unset. The kernel counts this limit per real user id across the whole host: every process and thread of that uid in every container that shares the host's user namespace, and in any host login with the same numeric uid, not only the driver's. Every HERD image runs as uid 1000, so a set value is measured against every HERD stack on the host plus that other load, and a driver that starts a thread or a process (an SSH driver built on netmiko or paramiko does) fails once the count reaches it. The default bound on a runaway driver is `EXECUTION_PIDS_LIMIT` instead. Set this only for a deployment that runs without that cgroup limit (see the row below), and then give the execution service a uid of its own and a value above everything that uid runs. |
| `EXECUTION_PIDS_LIMIT` | `1024` | The most processes and threads the execution container may hold, the service's own and every driver child's and what they start, set as the container's cgroup process limit (compose `pids_limit` on the `execution` service, issue #1747). `docker-compose.yml` interpolates `${EXECUTION_PIDS_LIMIT:-1024}`, read from the shell environment or `.env`, into `pids_limit` and into the service's environment, where only the startup line that says which process bound is in force reads it (a WARNING when none is, CFG-SBX-11). `0` or `-1` removes the limit, and with it the bound (compose drops the key for 0 and passes -1, Docker's "no limit"). The kernel counts it for that one container, so load in other stacks, other containers, or host logins never fails a driver, and a driver that starts processes or threads without bound stops at it: its next start is refused, and a run whose driver raises on that refusal is recorded failed with `driver could not start a thread or process: a limit refused it (EXECUTION_PIDS_LIMIT, DRIVER_RLIMIT_NPROC, DRIVER_RLIMIT_AS_BYTES)`. A process counts until it is reaped; the container runs with `init: true`, whose init reaps the processes a driver started once its call's process group is killed. The limit covers the service too: while a runaway driver holds the container at it, a driver call that reaches the sandbox (a call from the event consumer or the health poller, and an API call whose authentication finds an idle worker thread) is refused with `driver not started: the execution service could not start a thread or process (EXECUTION_PIDS_LIMIT)`, an authenticated API request that needs a new worker thread fails instead (a 500, with no run recorded and without that text), and the container's health check cannot start its probe. That lasts until the runaway's call ends and its group is killed, at the latest at the call's timeout: `STATUS_CHECK_TIMEOUT_SECONDS` (10) for `status`, `VALIDATE_DRY_RUN_TIMEOUT_SECONDS` (10) for the package validator's dry run, `EXECUTION_TIMEOUT_SECONDS` (30) for every other action, and `RECIPE_TIMEOUT_SECONDS` (300) for a recipe step, so up to 300 seconds by default. After five failed probes, about 75 seconds, Docker marks the container unhealthy and Traefik stops routing `/api/execution` to it until a probe passes again; `/health` keeps answering inside the container, and nothing restarts it. A process the driver moved to a session of its own is not killed with the group and holds its share until `docker compose restart execution`. Sizing of the default, with the worker pool at `min(32, CPUs + 4)` threads, 32 at most: the service's own (the init, the main thread, the pool's 32, anyio's pool of at most 40, 6 for a reloader in development: 80), the health check and a pip install (8), and as many driver calls at once as the pool has threads, each its exit watcher thread, its child, and 14 threads or processes of its own (32 x 16 = 512): 600, with 424 to spare (on a 2-core host the pool has 6 threads: 54 + 8 + 96 = 158). Raise it for drivers that start more threads each. Below about the pool's size plus 10 (42 with 32 threads, 16 with 6) the service cannot start: it starts every thread of the pool before it serves, next to the init, the main thread, a health check probe in flight (2), and 6 allowed for a reloader in development, and the startup fails with `WorkerPoolStartFailed`, whose message names the value to set; without the development reloader the container then exits and its restart policy starts it again, over and over ([TROUBLESHOOTING.md](TROUBLESHOOTING.md)). It needs the cgroup `pids` controller: Docker applies it on cgroup v1 and v2 and in rootless mode on cgroup v2 with systemd; elsewhere (`docker info` shows `PidsLimit: false`) the daemon drops it with a warning, and `DRIVER_RLIMIT_NPROC` is then the only bound. `docker inspect --format '{{.HostConfig.PidsLimit}}' <execution container>` shows the value in force. |
| `ALLOW_DRIVER_PIP_INSTALL` | `false` | When `true`, a driver package's `requirements.txt` is `pip install`ed at execution time. Off by default: a runtime install pulls network code as the service user. When off, vendor deps into the package's `_deps/`. |
| `EXECUTION_POLLER_ONLY` | `false` | When `true`, this replica skips mounting the HTTP API routers at startup and runs only the background machinery (health scheduler, NATS consumer, outbox relay) plus the bare `/health` liveness route (issue #24). Lets the same image run a horizontally scaled poller fleet next to API replicas; pair the API replicas with `HEALTH_POLL_SCHEDULER_ENABLED=false` for a clean split. Concurrent pollers against one schema are safe: due rows are claimed with `SELECT ... FOR UPDATE SKIP LOCKED` plus a conditional update, so two replicas never poll the same device. |

The execution service also hosts the periodic health-poll scheduler (ROADMAP #13). Each polled device runs the existing driver `login`, `status`, `logout` sequence on its configured cadence; outcomes drop into `device_health_status` and history persists in `execution_runs`.

| Variable | Default | Purpose |
|---|---|---|
| `HEALTH_POLL_SCHEDULER_ENABLED` | `true` | Enable the in-process asyncio scheduler. Set to `false` for read-only replicas or debugging. |
| `HEALTH_POLL_SCHEDULER_TICK_SECONDS` | `30` | Tick cadence. Each tick scans `device_health_status` for due rows and fires up to `HEALTH_POLL_BATCH_SIZE`. Lowering this finds due rows faster but increases DB load. |
| `HEALTH_POLL_BATCH_SIZE` | `10` | Maximum due rows one tick claims (issue #24). Rows past the batch stay due and are picked up by later ticks, or by another poller replica. The default matches the pre-#24 hardcoded limit of 10. |
| `HEALTH_POLL_MAX_CONCURRENCY` | `1` | Maximum scheduler polls in flight at once within a replica (issue #24). Each poll runs a driver subprocess, so this bounds the scheduler's live subprocesses (manual executions and provisioning are not covered by this bound); polls past the limit wait and are reported as `polls_deferred` in the per-tick `health_tick` log. Polls execute on asyncio's shared default thread pool (`min(32, cpus + 4)` workers), so values above that pool size cannot run in parallel and queue while already claimed; the scheduler logs a startup warning when the setting exceeds the pool. Keep it at or below the pool size and scale poller replicas for more throughput. The default of 1 matches the pre-#24 strictly sequential firing. |
| `HEALTH_POLL_IN_USE_INTERVAL_SECONDS` | `0` | Poll interval for devices in the in-use tier, entered when a consumed `reservation.created`/`reservation.updated` event names the device and left on `completed`/`cancelled`/`failed` (issue #24). Moving to in-use also pulls the device's `next_poll_at` earlier (never later) so the faster cadence starts promptly; a poll already in flight during the transition reschedules once more on its old cadence before converging. `0` (default) disables the override: the registry-resolved interval (device or template `poll_interval_seconds`) applies, exactly the pre-tier behavior. |
| `HEALTH_POLL_IDLE_INTERVAL_SECONDS` | `0` | Poll interval for devices in the idle tier (not under an active reservation). `0` (default) disables the override so the registry-resolved interval applies. The tier itself is persisted on `device_health_status.poll_tier`, so it survives a service restart even though the lifecycle events do not replay. |
| `HEALTH_POLL_REGISTRY_REFRESH_SECONDS` | `300` | How often the scheduler re-fetches the device list from inventory's `/devices/health-config` endpoint. New devices or interval changes take effect within roughly this window. |
| `HEALTH_POLL_MAX_CONSECUTIVE_FAILURES` | `3` | Failures past this threshold trigger exponential backoff with jitter, so an UNREACHABLE device does not flood `execution_runs`. |
| `HEALTH_POLL_BACKOFF_CAP_SECONDS` | `3600` | Upper bound on backoff between polls. |
| `HEALTH_POLL_NOTIFY_ENABLED` | `true` | Publish a `device.health_transition` NATS event when a device crosses the failure threshold (bad_news) or recovers. Set to `false` to silence alerts without rolling back the publisher code. |
| `TEMPLATE_CACHE_TTL_SECONDS` | `300` | How long the health-poll path caches a fetched template (keyed by template_id) before re-fetching from inventory (issue #316). A lab sharing a handful of templates across many devices otherwise re-fetches the same template on every poll; a hit within this window skips the inventory call. Scoped to the health scheduler only, not the on-demand executions router or the NATS consumer's own cache, so a just-edited template is still immediately visible there. A failed fetch is never cached. |

The execution service also runs the per-connection wiring auto-retry channel (ADR 0007 Decision 6, issue #345 P3b). A hardware apply failure during a fork-save reconcile lands a `FAILED` row rather than rolling back the durable save; a background sweep reattempts the hardware-retryable ones (a driver or login failure, or a driver package download that failed while inventory was unreachable, issue #1002), with the pinned unresolvable and not-a-simple-chain rows (a broken driver package included) left for a fork re-save. Since ADR 0009 phases 4 and 5 the channel covers all three layers, sweeping `l1_connection_assignments`, `l2_port_assignments`, and `route_assignments`. The channel is batch-capped per tick exactly like the health scheduler, and mirrors its run-mode posture: enabled by default so a poller-only replica runs it, set `false` on API replicas to keep the work on the poller fleet.

| Variable | Default | Purpose |
|---|---|---|
| `WIRING_RETRY_ENABLED` | `true` | Enable the in-process background wiring auto-retry channel. Set to `false` on API replicas (paired with `EXECUTION_POLLER_ONLY=false`) so the sweep runs only on the poller fleet, the same split `HEALTH_POLL_SCHEDULER_ENABLED` provides for the health scheduler. Disabling it leaves FAILED rows for manual retry only (the owner-gated `POST /reservations/{id}/wiring/retry` proxy). |
| `WIRING_RETRY_INTERVAL_SECONDS` | `60` | Seconds between auto-retry ticks. A tick that raises backs off exponentially up to a cap, then resets on the next healthy tick, exactly like the health scheduler loop. |
| `WIRING_RETRY_BATCH_SIZE` | `20` | Maximum FAILED rows one tick reattempts (issue #345), applied per layer: the tick claims up to this many L1, L2, and L3 rows each, so the worst case is three times this value. Rows past the batch stay `FAILED` and are swept on later ticks. A row with a pinned not-retryable reason, and a build row of an ended (frozen) reservation, are left out by the select and do not count toward the batch (issue #1190). A selected row can still be left unchanged: when an upstream read fails during a layer's retry (intent, switch, template, or fabric; either direction), the rows it covers are not driven and count no attempt, so a batch of them delays newer rows until the upstream answers again. A failed switch, template, or fabric read passes over only its own reservation's rows, and the rest of the batch is driven (issue #1204). Bounds the driver subprocesses one tick can spawn, the same role `HEALTH_POLL_BATCH_SIZE` plays for polls. |
| `WIRING_RETRY_MAX_ATTEMPTS` | `10` | Cumulative driver-attempt cap for the auto-retry channel. `attempts` accumulates every driver call ever spent on a connection (the in-line apply plus each reattempt), so a row whose `attempts` reaches this cap is no longer auto-swept and is parked `FAILED` for manual retry only. The manual retry proxy ignores this cap by design, since it is the fallback for a parked row. |

## Inventory service (optional storage overrides)

Driver packages are stored locally by default. To use MinIO (or any S3-compatible store):

| Variable | Default | Purpose |
|---|---|---|
| `DRIVER_STORAGE_PATH` | `/data/drivers` | Local filesystem path for driver packages. Ignored when MinIO is configured. |
| `DRIVER_MAX_SIZE_BYTES` | `10485760` | Maximum accepted size (in bytes) of an uploaded driver package. Default is 10 MB. Separately, and not configurable, the upload refuses with 422 a `driver_metadata.json` over 1 MiB or a `.tar.gz` holding a tar header record over 1 MiB (issue #1180; see [DRIVERS.md](DRIVERS.md)). |
| `MINIO_ENDPOINT` | (empty) | Set to enable MinIO; endpoint like `minio:9000`. |
| `MINIO_ACCESS_KEY` | (empty) | Required when MinIO is configured. |
| `MINIO_SECRET_KEY` | (empty) | Required when MinIO is configured. |
| `MINIO_BUCKET` | `herd-drivers` | Bucket name. Inventory creates the bucket at startup when it is missing. |
| `MINIO_USE_SSL` | `false` | TLS for MinIO connection. |

Inventory also hosts the apply-job scheduler that runs scheduled device-config apply jobs:

| Variable | Default | Purpose |
|---|---|---|
| `APPLY_SCHEDULER_ENABLED` | `true` | Enable the in-process asyncio scheduler that polls for due apply jobs and dispatches them. Set to `false` to run inventory without the scheduler (useful for read-only replicas or debugging). |
| `APPLY_SCHEDULER_INTERVAL_SECONDS` | `30` | Polling interval. Lower values find due jobs faster but increase DB load. Reservation-bound jobs only fire while the reservation is active; the scheduler skips (does not catch up) past-due windows. `docker-compose.override.yml` (dev/test only) pins `2`, so `tests/integration/test_config_apply_flow.py` sees its scheduled job fire inside the 30 s test cap; `make prod` uses the default above. |
| `APPLY_JOB_MAX_HORIZON_DAYS` | `30` | How many days into the future `scheduled_for` may be set at schedule time (issue #704); requests beyond the horizon are rejected with 422. Bounds how stale a job's schedule-time authorization can get before it fires, on top of the fire-time re-check below. |

Test-only fault-injection seam (issue #214):

| Variable | Default | Purpose |
|---|---|---|
| `HERD_FAULT_INJECTION` | unset | Test-only. When truthy (`1`/`true`/`yes`/`on`), the internal `POST /devices/{id}/status` endpoint returns 503 for any device whose name carries the `__herd_fault_status__` sentinel, and `POST /devices/status/batch` returns 503 for a whole batch that lists such a device, writing none of it, letting integration tests drive the provisioning FAILED path. Double-gated (env set AND the sentinel name), so it is inert for normal devices. Set only in `docker-compose.override.yml` (dev/test), which `make prod` excludes, so production never enables it. |

## Notifications service

| Variable | Default | Purpose |
|---|---|---|
| `PREFERENCES_CACHE_TTL_SECONDS` | `30` | In-process TTL for cached per-user notification preferences fetched from user-profile. Only an answer is cached: a failed read uses the defaults for that event alone and the next event asks again (issue #1075). |
| `AUTH_SERVICE_URL` | `http://auth:8000` | Base URL for auth's `/internal/admins` endpoint, used by the health-transition recipient resolver. |
| `RESERVATIONS_SERVICE_URL` | `http://reservations:8000` | Base URL for reservations' `/internal/active-users` endpoint, used to find users with an active reservation on a device that's transitioning. |
| `HEALTH_NOTIFY_ADMIN_CACHE_TTL_SECONDS` | `60` | In-process TTL for the cached list of admin user-ids used to fan out `device.health_transition` events. Admin list rarely changes so a longer TTL is fine. Only an answer is cached (an empty list from auth included): a failed lookup covers that event alone and the next event asks again (issue #1075). |

### Outbound channels (ROADMAP #40)

Transport config for the email, chat, and webhook dispatchers. All are instance-level: per-user opt-in is the channel toggle in `/settings`, not per-user credentials. A channel is "configured" only when its required settings are present; an unconfigured channel a user has opted into is a logged no-op, never an error. Outbound channels default off in preferences, so none of these need to be set for the in-app channel to keep working.

| Variable | Default | Purpose |
|---|---|---|
| `SMTP_HOST` | empty | SMTP server host. Email channel is configured only when `SMTP_HOST` and `EMAIL_FROM` are both set. |
| `SMTP_PORT` | `587` | SMTP server port. |
| `SMTP_USERNAME` | empty | SMTP auth username. When empty, no login is attempted (open relay or IP-allowlisted server). |
| `SMTP_PASSWORD` | empty | SMTP auth password. Use a secrets mechanism, not a plaintext `.env`, in production. |
| `SMTP_USE_TLS` | `true` | Issue STARTTLS before sending. |
| `SMTP_TIMEOUT_SECONDS` | `10` | Socket timeout for the SMTP send. |
| `EMAIL_FROM` | empty | From-address on outbound email. Required (with `SMTP_HOST`) to enable the email channel. |
| `CHAT_WEBHOOK_URL` | empty | Slack-style incoming-webhook URL. The chat message is POSTed as `{"text": ...}`, which Slack, Mattermost, and Rocket.Chat all accept. Setting this enables the chat channel. |
| `CHAT_TIMEOUT_SECONDS` | `10` | HTTP timeout for the chat POST. |
| `OUTBOUND_WEBHOOK_URL` | empty | Destination for the outbound webhook. Webhook channel is configured only when this and `WEBHOOK_SIGNING_SECRET` are both set. |
| `WEBHOOK_SIGNING_SECRET` | empty | HMAC-SHA256 key. The notification body is signed and sent as `X-HERD-Signature: sha256=<hex>`; the receiver recomputes the HMAC over the received bytes to authenticate the payload. An unsigned outbound webhook is never sent. |
| `WEBHOOK_TIMEOUT_SECONDS` | `10` | HTTP timeout for the webhook POST. |

`AUTH_SERVICE_URL` (above) also backs the email and chat dispatchers' recipient lookup via auth's `/internal/users/{id}/contact` endpoint, so `INTERNAL_API_TOKEN` must match on auth and notifications for outbound email and chat to resolve an address.

The notifications service runs two durable NATS consumers: one on `herd.reservations.*` (DLQ `herd.reservations.dlq.notifications`) and one on `herd.health.*` (DLQ `herd.health.dlq.notifications`). Distinct durables so a stuck health-event subscriber cannot block reservation events and vice versa. Absence of NATS is non-fatal at startup: the REST API still works, and a service that could not connect at startup retries the connect in the background (1 second, doubling up to 60 seconds, issue #1350) and starts its consumers once it succeeds, with no restart. Consumers that connected at startup reconnect on their own when NATS returns.

## Reservations service

| Variable | Default | Purpose |
|---|---|---|
| `EXPIRATION_INTERVAL_SECONDS` | `60` | How often the expiration loop wakes up to activate `PENDING` reservations, complete `ACTIVE` ones whose windows closed, and emit upcoming-expiry reminders. The same tick runs the reconcilers that ride the sweep: the stranded-provisioning backstops (`PROVISION_TIMEOUT_SECONDS` below), fork archiving for ended reservations, the wiring-heal staging check, the missing-fork backstop, and the pending device-prune retry. Since issue #702 the purpose-classify reconciler no longer rides this loop; see `PURPOSE_CLASSIFY_INTERVAL_SECONDS` below. The dev/test `docker-compose.override.yml` pins this to `5` so sweep-dependent integration tests fit inside their timeout. At least `1`: a value below `1`, or a non-integer, stops the service at startup (issue #1736), since a loop that sleeps `0` or less would query the database without pause. |
| `EXPIRY_REMINDER_LEAD_SECONDS` | `3600` | Lead window before `end_time` in which the expiration task publishes a `reservation.expiring_soon` event onto `HERD_RESERVATIONS` (ROADMAP #40). An ACTIVE reservation whose `end_time` is within this many seconds of now, and still in the future, gets exactly one reminder, deduped via `expiry_reminder_sent_at`. `0` disables the reminder; a negative or non-integer value stops the service at startup (issue #1736). |
| `RESERVATION_START_GRACE_SECONDS` | `300` | On create, a `start_time` earlier than now minus this grace is rejected (422), so a user cannot book a window that already passed. The grace tolerates clock skew and "start now". It also sets the scheduled-vs-immediate boundary: a `start_time` more than this grace in the future is created `PENDING` and provisioned by the expiration task at start_time, while a booking within the grace is provisioned immediately. The expiration loop activates `PENDING` reservations whose start has ticked past. `0` allows no grace (a start earlier than now is refused); a negative or non-integer value stops the service at startup (issue #1736), since a negative grace would refuse every start earlier than now plus its absolute value. |
| `RESERVATION_MAX_DURATION_SECONDS` | `2592000` | A window longer than this (default 30 days) is rejected, guarding against runaway or typo'd bookings: on create (422), and on a PATCH that sets a new `end_time`, judged from the stored start (400, same wording; issue #995). A window of exactly the cap is accepted. `0` disables the cap; a negative or non-integer value stops the service at startup (issue #1736), since a negative cap would refuse every window. |
| `RESERVATION_MAX_START_AHEAD_SECONDS` | `31536000` | On create, a `start_time` later than now plus this (default 365 days) is rejected (422), so a typo in the year cannot book a device years ahead (issue #1556). A start of exactly now plus the bound is accepted. The refusal reads `start_time is too far in the future (more than 365 days after now)`: whole days in days, any other value in seconds (`more than 90000s after now`). `0` disables the bound; a negative or non-integer value stops the service at startup. Only create is judged: PATCH cannot move a start, so a reservation already starting beyond the bound stays readable, editable, and cancellable. |
| `PROVISION_TIMEOUT_SECONDS` | `900` | Provisioning backstop deadline for both stranded-reservation sweeps in the expiration task. Dynamic branch (ADR 0004, issue #32): a `PENDING_PROVISION` reservation carrying `dynamic_requests` that entered `PENDING_PROVISION` more than this many seconds ago is failed (`reservation.failed` is staged), so a lost provision-result callback from the execution service can never strand a reservation. Physical-only branch (issue #318): a physical-only `PENDING_PROVISION` reservation stranded past the same deadline (for example by a process restart in the inventory-flip window) is reverted to `PENDING` via compare-and-swap, its exclusive devices are released holder-aware (issue #993), and a later cycle re-runs the flip and activation; nothing is torn down because no `reservation.created` was emitted yet. Both branches measure from `reservations.provision_started_at`, the time the row entered `PENDING_PROVISION` (issue #997), so a later write such as a purpose-category edit does not restart the clock; a row with no stamp (it predates migration 0017) is measured from `updated_at`. `0` disables both backstops; a negative or non-integer value stops the service at startup (issue #1736). |
| `OUTBOX_RELAY_TICK_SECONDS` | `5.0` | Transactional outbox relay (issue #21) fallback poll cadence in seconds: since issue #682, a committed write wakes the relay immediately (see `OUTBOX_WAKE_ON_WRITE` below), so this tick is now the backstop for a missed or not-yet-reconnected notification, and for any non-Postgres dialect. A NATS outage backs this off exponentially and a healthy tick resets it. |
| `OUTBOX_BATCH_SIZE` | `100` | Maximum outbox rows the relay publishes per drain. Each row is claimed with `FOR UPDATE SKIP LOCKED` and published with a `Nats-Msg-Id` header for publisher-side dedup. A drain that comes back exactly this many rows loops immediately for the remainder instead of waiting out `OUTBOX_RELAY_TICK_SECONDS`, since Postgres collapses one commit's writes into a single NOTIFY regardless of how many rows it staged. |
| `OUTBOX_RETENTION_SECONDS` | `604800` | How long published outbox rows are retained before the relay prunes them; default 7 days. |
| `OUTBOX_WAKE_ON_WRITE` | `true` | Issue #682: on Postgres, `enqueue_event` issues `SELECT pg_notify(channel, '')` on the committing session, and the relay runs a supervised LISTEN task that drains immediately on that notification instead of waiting out `OUTBOX_RELAY_TICK_SECONDS`. `false` is the ops escape hatch back to tick-only (pre-#682) behavior; the tick keeps running as the fallback either way. No-op on SQLite (unit tests) or any non-Postgres dialect. |
| `CALENDAR_MAX_SPAN_DAYS` | `366` | `GET /calendar` has no `LIMIT` and no pagination, so a window (`range_end - range_start`) wider than this is rejected (422) rather than silently loading and holding an unbounded result set in memory (issue #315). `0` disables the cap; a negative or non-integer value stops the service at startup (issue #1736). |
| `UTILIZATION_MAX_SPAN_DAYS` | `366` | `GET /reports/utilization` and `/reports/utilization.csv` have no `LIMIT` and no pagination, so a window (`end - start`) wider than this is rejected (422) rather than silently loading and holding an unbounded result set in memory (issue #389, the deferred sibling of #315). `0` disables the cap; a negative or non-integer value stops the service at startup (issue #1736). |
| `PURPOSE_CATEGORIES` | `qa_regression,support_case_replication,feature_development,customer_demo_poc,training,performance_benchmark,other` | Lab purpose classification taxonomy (issue #646 phase 1, decisions recorded for ADR 0013): a comma-separated list that replaces the default whole. `POST /` and `PATCH /{id}/purpose-category` validate `purpose_category` against this list (422 with `Unknown purpose_category; allowed: <list>` otherwise); `GET /purpose-categories` returns it verbatim, in order. It is a plain string list, not a Postgres enum and not a categories table, so a reservation keeps its `purpose_category` value even after that value is removed from this list. Not exposed in the config UI (`config_schema.py`), matching the other reservations-specific tuning knobs on this list (`EXPIRATION_INTERVAL_SECONDS` and its neighbors above). |
| `AI_ORCHESTRATOR_SERVICE_URL` | `http://ai-orchestrator:8000` | Base URL the purpose-classify reconciler (issue #646 phase 2) calls for `POST /internal/classify-purpose`. Passed explicitly in `docker-compose.yml` even though the default already matches the compose service name, mirroring `INVENTORY_SERVICE_URL` and the other inter-service URLs above. |
| `PURPOSE_CLASSIFY_INTERVAL_SECONDS` | `60` | How often the purpose-classify reconciler's own loop wakes up (issue #702). Split out of `EXPIRATION_INTERVAL_SECONDS` because this is the only sweep reconciler bound by an LLM call rather than a DB or fast HTTP round trip: `PURPOSE_CLASSIFY_BATCH_SIZE` rows per tick, each up to `PURPOSE_CLASSIFY_TIMEOUT_SECONDS`, means a single tick can run for minutes, and coupling that to the same loop as activation/completion/the provisioning backstops/fork archiving/wiring heal/pending prune would delay all of them behind a slow or hung orchestrator. The dev/test `docker-compose.override.yml` pins this to `5` like `EXPIRATION_INTERVAL_SECONDS`. The stacks that decide a result layer `docker-compose.ai-mock.yml` over it, which sets `86400` (issue #1408): there the classifier answers at once, so a 5-second loop would classify a cancelled reservation before a test that needs it unclassified reads it; those stacks classify only through the on-demand trigger, which `tests/integration/test_purpose_review_flow.py` uses. At least `1`: a value below `1`, or a non-integer, stops the service at startup (issue #1736). |
| `PURPOSE_CLASSIFY_BATCH_SIZE` | `20` | Maximum reservations the reconciler classifies per tick, oldest `purpose_classify_requested_at` first (issue #646 phase 2, ADR 0013 point 8). At least `1`: a value below `1`, or a non-integer, stops the service at startup (issue #1736), since a batch of none would never classify a row. |
| `PURPOSE_CLASSIFY_MAX_ATTEMPTS` | `3` | Per-row cap on reconciler attempts. A "failed" outcome (a non-transient non-200 status, or a 200 whose body is not a usable suggestion: one that does not parse, or anything but a JSON object with a string `top_category`, issue #1543) increments a row's `purpose_classify_attempts`. Issue #706: a "transient" outcome (429, 502, 503, or 504, or any other transport error) and a "feature_off" or "forbidden" 403/404 do NOT count as an attempt and end the whole tick immediately, since none of those are per-row problems (a sustained transient condition or a stale internal token must not burn a row's whole attempt cap). A "timeout" outcome (2026-09-05 amendment, `httpx.TimeoutException`) DOES count as an attempt and does NOT end the tick: a timeout costs the provider up to `PURPOSE_CLASSIFY_TIMEOUT_SECONDS` trying to answer for that one row specifically, so it is per-row evidence rather than provider-wide evidence, and treating it as tick-ending previously let one slow row stall every row behind it forever. A row at the cap is skipped until an admin backfill (`POST /admin/purpose/backfill`) or a config change makes it worth retrying, and reservations reports it as no longer pending classification, so the AI orchestrator's idle-conversation sweeper stops keeping its transcripts (issue #1067). At least `1`: a value below `1`, or a non-integer, stops the service at startup (issue #1736), since a cap of none would let no row be tried. |
| `PURPOSE_CLASSIFY_TIMEOUT_SECONDS` | `30.0` | Per-call timeout for the reconciler's `POST /internal/classify-purpose` call. Exceeding it counts an attempt against the row being classified (see `PURPOSE_CLASSIFY_MAX_ATTEMPTS` above) and moves the reconciler on to the next row in the same tick, rather than ending the tick. A finite number above zero (type `UpstreamTimeoutSeconds`): `0`, a negative value, `nan`, `inf`, or a non-number stops the service at startup (issue #1736), since a timeout of `0` or less times every call out at once and spends every row's attempts. |

The execution service runs the same outbox relay for the `device.health_transition` event and, since issue #682, honors the same four variables as reservations above (`OUTBOX_RELAY_TICK_SECONDS`, `OUTBOX_BATCH_SIZE`, `OUTBOX_RETENTION_SECONDS`, `OUTBOX_WAKE_ON_WRITE`), each defaulting exactly as `herd_common.outbox.run_outbox_relay` does (5s tick, 100 batch, 7-day retention, wake-on-write enabled).

## Integration service

The integration service (issue #33) exposes the versioned `/api/v1` external reservation
facade and fans reservation lifecycle and device health events out to admin-registered
outbound webhooks, consumed via its own two NATS durable consumers (one on
`HERD_RESERVATIONS`, one on `HERD_HEALTH`).

| Variable | Default | Purpose |
|---|---|---|
| `DB_SCHEMA` | `integration` | Per-service schema for the integration service's tables. |
| `WEBHOOK_DELIVERY_TIMEOUT_SECONDS` | `10.0` | HTTP timeout for a single outbound webhook delivery attempt. |
| `WEBHOOK_DELIVERY_ATTEMPTS` | `4` | Maximum delivery attempts (including the first) before a webhook delivery is recorded as dead-lettered. |
| `WEBHOOK_TEST_SINK_ENABLED` | `false` | When true, registers the test-only sink (`POST /webhooks/echo` and `GET /webhooks/echo/hits`) used to assert webhook deliveries in integration tests. The POST answers only callers inside the stack network: a request carrying `X-Forwarded-For` or `X-Real-Ip`, which Traefik adds to everything it forwards, is refused with 403. The hit count requires an admin token (issue #1107). Only `docker-compose.override.yml` sets it; leave it off outside test environments. |
| `WEBHOOK_ALLOWED_HOSTS` | empty | Comma-separated hostnames or CIDRs that a webhook `target_url` may use even though they resolve to non-public addresses. A hostname matches the URL host exactly (case-insensitive) and is admitted without resolving it; a CIDR (or a single address) admits any resolved address inside it. With it empty, every destination host must resolve to public addresses only, checked at registration (422 `target_url must resolve to a public address`) and again before each delivery (a `failed` ledger row with `destination not allowed`). A malformed CIDR refuses to start the service. `docker-compose.override.yml` sets `integration,reservations` for the live tests; `make prod` leaves it empty. |

## Build identifier (issue #846)

Two Docker build args, not runtime configuration: they are computed on the HOST by the
Makefile (`.git` is in no Docker build context) and passed into every service image and
the frontend image at `docker compose build` time. They are not part of the config
schema and never appear in `config.json` or the config editor.

| Variable | Default | Set by | Purpose |
|---|---|---|---|
| `HERD_BUILD` | `dev` | Makefile, computed unless already set | `git describe --tags --always --dirty` run against the checkout. The tag alone at a tagged release commit (`v0.5.0`); otherwise `vX.Y.Z-N-g<hash>` counting commits since the last tag; a bare short hash when no tag is reachable (a shallow clone with no tags fetched, the default for `actions/checkout` in `ci.yml` and `nightly.yml`); a `-dirty` suffix when the working tree has uncommitted changes. |
| `HERD_BUILD_DATE` | (empty) | Makefile, computed unless already set | The HEAD commit date, normalized to UTC ISO 8601 (`TZ=UTC git log -1 --date=format-local:%Y-%m-%dT%H:%M:%SZ --format=%cd`). Deliberately the commit date, not the wall clock at build time: a wall-clock value changes on every `make up`, which would change every image ID and recreate all 14 containers HERD builds (the twelve services, the restarter, and the frontend) on every start, while the commit date is stable for a given commit and reproducible. |

Both variables degrade without error when git is missing or the checkout is not a
repository: `HERD_BUILD` falls back to the literal `dev` and `HERD_BUILD_DATE` to an
empty string, and a build with no args given still succeeds. `make version` prints
what the Makefile computed without building anything. A value
already present in the environment (set by CI or a release script) is used as-is and
skips the git calls; the Makefile guards the computation with `$(origin ...)`, not a
plain `?=` default, specifically so an exported value always wins. A bare `docker compose build`
invoked outside the Makefile (as the `integration` job in `ci.yml` and the full-stack
job in `nightly.yml` both do) passes neither var, so those images report `HERD_BUILD=dev`
and an empty `HERD_BUILD_DATE`; that is the documented degraded case, not a bug. Backend
services surface both as env vars (`ENV HERD_BUILD=... HERD_BUILD_DATE=...` near the end
of each `services/*/Dockerfile`, after the dependency-install layers so a build-string
change never invalidates the slow `uv export`/`uv pip install` layers); the frontend
receives the `VITE_`-prefixed equivalents below.

## Frontend (Vite build-time)

These are baked into the bundle at build time (Vite reads `VITE_*` env vars during `npm run build`). To change one you rebuild the frontend image (`docker compose up -d --build frontend`). The frontend has no feature flags: issue #1338 removed the assistant's, when the multi-turn chat became the only reservation assistant UI.

| Variable | Default | Purpose |
|---|---|---|
| `VITE_HERD_BUILD` | `dev` | The build identifier, mapped in `docker-compose.yml` from the host `HERD_BUILD` value described above (Vite only bakes in vars that carry the `VITE_` prefix). |
| `VITE_HERD_BUILD_DATE` | (empty) | The build date, mapped from the host `HERD_BUILD_DATE` value described above. |

## E2E test runner

Knobs read by `tests/e2e/conftest.py` and `pytest tests/e2e/`, not by the running stack itself.

| Variable | Default | Purpose |
|---|---|---|
| `E2E_HOST_BASE_URL` | `https://localhost` (under make, `https://<gateway host>[:<HTTPS port>]`) | HERD URL as seen by the pytest process on the host, used by Playwright tests and by host-side API calls made from Selenium test fixtures. The Makefile exports `$(GATEWAY_URL)` (see `HERD_GATEWAY_BIND` and `HERD_GATEWAY_HTTPS_PORT`) as its default, so `make test-e2e` follows the bind address and the port; a value already in the environment wins, except under `make ... STACK=<project>`, where the extra stack's own URL does. |
| `HERD_BASE_URL` | `https://localhost/api` (under make, `https://<gateway host>[:<HTTPS port>]/api`) | Gateway API root for the host-side harnesses that address a running stack: `seedtools` (after `SEED_BASE_URL`), the integration, contract, and NOS lab via-stack suites, and `make test-load`, whose locust `--host` drops a trailing `/api`. The Makefile exports it the same way as `E2E_HOST_BASE_URL`. |
| `SELENIUM_HUB` | `http://localhost:4444/wd/hub` (under make, the port is `HERD_SELENIUM_PORT`) | WebDriver endpoint of the Selenium Grid the Selenium tests drive. The Makefile exports it from `HERD_SELENIUM_PORT` the way it exports `HERD_BASE_URL`. |
| `HERD_SELENIUM_PORT` | `4444` | Host port of the e2e Selenium Grid's WebDriver endpoint (container port 4444, unauthenticated), always on `127.0.0.1` (issue #964); `docker-compose.override.yml`, profile `e2e`. |
| `HERD_SELENIUM_VNC_PORT` | `7900` | Host port of the Selenium container's noVNC view (container port 7900, unauthenticated), always on `127.0.0.1`. |
| `NATS_URL_HOST` | `nats://localhost:4222` (under make, the port is `HERD_NATS_PORT`) | NATS URL the integration suite's host-side checks connect to (`tests/integration/`). The Makefile exports it from `HERD_NATS_PORT` the way it exports `HERD_BASE_URL`. |
| `HERD_E2E_REQUIRE_NO_SKIP` | (unset) | Set to `1` (by `make test-e2e-seeded` and `make test-smoke`) to fail the run if any non-exempt test skips; see the seeded-stack skip gate in `tests/e2e/conftest.py`. |
| `HERD_E2E_ARTIFACT_DIR` | `<tempdir>/herd-e2e-artifacts` (under `make ... STACK=<project>`, `$TMPDIR` or `/tmp`, then `/herd-e2e-artifacts-<project>`) | Root directory failure artifacts (screenshot, page HTML, console log, traceback, metadata) are written under when an e2e test fails during its call or setup phase. One subdirectory per failing test, named from its sanitized nodeid (prefixed `setup-` for a setup failure); overwritten on rerun. Nothing is written for a passing test. See `docs/TROUBLESHOOTING.md`. |
| `HERD_LOAD_RESULTS_DIR` | `$TMPDIR/herd-load-results` (`/tmp/herd-load-results` when `TMPDIR` is unset; under `make ... STACK=<project>`, `$TMPDIR` or `/tmp`, then `/herd-load-results-<project>`) | Read by the Makefile, not by a test runner: where `make test-load` writes locust's `--csv` files (prefix `load`) and its p95 budget verdict `load_p95_budgets.txt`, and the OIDC sign-in load of the gates and the nightly its CSV files (prefix `oidc`), whether the run passes or fails (issue #1305). An absolute path; each run overwrites its own files. nightly.yml sets it to `load-results` in its workspace and uploads the directory as the `nightly-load-stats` artifact on every run. See `docs/LOAD_TESTING.md`. |

## Database URLs (auto-computed)

Each service computes its own SQLAlchemy URL from `POSTGRES_*` vars. You do not normally set `DATABASE_URL` directly; it's derived. If you need to point a service at a different DB, override with `DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/db`.

Every DB-backed service also reads `DB_SCHEMA`, the Postgres schema it owns, defaulting to its own name: `auth`, `inventory`, `reservations`, `cabling`, `acl`, `execution`, `ai_orchestrator`, `user_profile`, `notifications`, `integration`, `secrets`. `docker-compose.yml` pins each one explicitly. Changing a value means the matching `CREATE SCHEMA` in `infra/postgres/init.sql` has to change too, and that file runs only on a fresh Postgres volume, so this is not a knob to turn on a live stack. The `config` service has no database and no `DB_SCHEMA`.

## Adding a new env var

1. Add the field to the service's `app/config.py` Settings class (Pydantic).
2. Add it to `config_schema.py` in the config service so it appears on the config page.
3. Add it here with name, default, and purpose.
4. Add an example to `.env.example`.

Secrets (API keys, passwords) should use Pydantic's `SecretStr` in `app/config.py` and be marked as password-type in `config_schema.py` so the config UI masks the input and redacts in GET responses.
