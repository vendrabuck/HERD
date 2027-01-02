# Operations Runbook

Day-2 operational procedures for whoever is running a HERD deployment. For initial install see [FRESH_SETUP.md](../FRESH_SETUP.md). For admin-level app tasks see [ADMIN_HANDBOOK.md](ADMIN_HANDBOOK.md).

## Quick-reference commands

```bash
make up            # start stack (dev mode: hot-reload)
make prod          # start stack (production mode)
make down          # stop stack, preserve volumes
make clean         # stop stack (volumes/data KEPT) + purge caches
make clean-data    # stop + delete all volumes including Postgres data (destructive)
make restart       # restart without losing data
make logs          # follow the running stack's logs (SERVICE=<svc> for one service)
make shell-<svc>   # open a shell in a database service's container (all but config)
make build         # rebuild images without starting
make migrate       # run alembic upgrade head in every migratable service (each also does at start)
make migrate-<svc> # single-service migration
make gate-down     # stop and purge the gate stack a `make everything` left serving (destructive)
make stack-up STACK=<project> STACK_PORT_BASE=<base>    # start an isolated test stack beside this one
make stack-down STACK=<project> STACK_PORT_BASE=<base>  # remove that stack, volumes included (destructive)
```

Commands in this document that name `$POSTGRES_USER` and `$POSTGRES_DB` need both values in your shell, unless they are inside `sh -c '...'`: `docker compose` reads `.env`, your shell does not.

`make clean` stops the stack and purges caches but KEEPS every Docker volume, so data survives. Every `down` variant (`down`, `clean`, `clean-data`, `gate-clean`) enables the `e2e` compose profile, so a Selenium container left by `make test-e2e` is stopped as well; a plain profile-less `down` would leave it running on host port 4444 and the next gate's e2e phase would fail at Selenium recreate before any test ran. The `make master` and `make everything` gates run in a separate `<dir>-gate` compose project and never touch the dev stack's volumes either. A successful `make everything` deliberately leaves that gate stack running and seeded (usable at `https://localhost`, or at the `HERD_GATEWAY_BIND` address when `.env` sets one, without re-seeding; `make gateway-url` prints which); `make gate-down` stops and purges it, after which `make up` restores the dev stack. The two projects publish the same host ports 80 and 443, so `make up`, `make dev`, and `make prod` refuse to start while another compose project publishes either port, naming the project that holds them (`scripts/check_gateway_ports_free.sh`, given the project name `docker compose config` reports for the checkout). The ports are settings (`HERD_GATEWAY_HTTP_PORT` and `HERD_GATEWAY_HTTPS_PORT`), and the guard checks the ones this checkout would use. `make logs` follows the stack that is running: the dev stack when it has containers, otherwise the HERD stack holding those ports when it is the only holder (a HERD stack is a compose project whose `traefik` service holds them, such as the gate stack after `make everything`), after a line naming it; when nothing holds them, more than one holder does, or the holder is not a HERD stack, it follows nothing, lists each holder with the command that follows its logs, and fails. Those lines go to stderr, so stdout carries only the logs. `make down` and `make restart` act on the dev project only, so they leave a serving gate stack alone. A gate run checks the same before it starts its stack: by then it has stopped this checkout's dev stack and purged this checkout's old gate stack, so only another checkout's stack can block it, and without the check its seed, integration, and e2e phases would run against that other stack. Each stack's Traefik discovers only the containers of its own compose project (`--providers.docker.constraints` on the `com.docker.compose.project` label, set in the `traefik` service's command in `docker-compose.yml`, which is Traefik's whole static configuration; there is no `traefik.yml`), so one project's containers never join another project's routes. A failed run tears the gate stack down itself. Every gate run, pass or fail, leaves the dev stack stopped (its `gate-clean` step stops it before anything else runs), so after a failed gate `make up` alone restores the dev stack with its data. `make clean-data` is the destructive variant: it drops every dev-stack volume including Postgres data. Never run it on an environment you care about without a backup. `make master-clean` goes further still: it runs the internal `_clean-images` helper first, which deletes this checkout's compose images (those labelled with its dev project or its gate project) and prunes dangling layers, then runs `master` with both image builds forced to `--no-cache` (master-quick's dev-project build and the gate stack's own build), so every image rebuilds from scratch; it does not touch the test labs' images, other checkouts' images, or unrelated images on the host.

To run a second stack beside a serving one, use `make stack-up STACK=<project> STACK_PORT_BASE=<base>`, with a base of 10000, 20000, 30000, 40000, or 50000. Every host port moves up by the base (plain HTTP is not published), so the gateway answers on base+443, and the stack has volumes and networks of its own. It is a test stack: the AI mock answers its AI requests, and `make prod` does not run under `STACK`. `make stack-down` with the same two variables removes its containers, volumes, networks, and built images; both targets refuse a project that `make stack-up` did not start. See "A second stack" in [DEVELOPMENT.md](specs/DEVELOPMENT.md#a-second-stack).

## Config-service first-run

There are two ways to get past the "login disabled" gate on a brand-new stack. Pick whichever fits your workflow.

### Option A: fill `.env` and skip the UI (recommended)

If your `.env` already has every required value, the config service auto-bootstraps on first startup. On boot, the service checks `/data/herd-config/config.json`; if the file is missing, every required var is present and non-empty in the process environment, and `AUTH_SECRET_KEY` and `AUTH_ALGORITHM` pass the services' startup rules (the secret not a `<...>` placeholder; the algorithm, when set, `HS256`, `HS384`, or `HS512`), it writes the file from those vars and the login form enables immediately. No wrench-icon detour, no manual paste.

Required values (also listed in `.env.example`):

- `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`: the stack needs them in `.env`, the only place the database credentials are set; the bootstrap neither needs nor copies them (see "Database connection" in `ENV_VARS.md`)
- `AUTH_SECRET_KEY` (generate with `openssl rand -hex 32`)
- `INTERNAL_API_TOKEN` (generate with `openssl rand -hex 32`)

Optional but recommended: `SUPERADMIN_EMAIL`, `SUPERADMIN_USERNAME`, `SUPERADMIN_PASSWORD` seed the initial admin account on first startup. They are not required for bootstrap; if omitted, create the first admin through the UI after setup.

Optional: `AI_API_KEY` and `AI_MODEL` enable AI topology generation. Leaving them blank is supported; the Use AI button then shows disabled, and hovering it says why.

If any required var is missing, the config service logs a warning listing them and falls back to Option B; a refused `AUTH_SECRET_KEY` or `AUTH_ALGORITHM` is logged the same way, with the refusal message, and nothing is written.

### Option B: use the config UI

1. Open `https://<host>`.
2. Click the wrench icon on the login page.
3. Log in with the config-page password. Set `CONFIG_ADMIN_PASSWORD` in `.env` before the first start to choose it. When it is unset, `make up` and the gate stack use the documented test password `admin123!` (`docker-compose.override.yml` sets it), so choose one on any such stack other machines can reach; `make prod` has no default, and the config service generates a random password and logs it once, at WARNING, when it first needs one (`docker compose logs config`). Set later, the variable takes effect at the config service's next start (`make prod` or `make up`) if the stored password is one nobody chose: a generated one that was not changed, or the test password on a stack that does not pass it (there, with the variable empty, a generated password takes its place). The log then holds one WARNING starting `Config sign-in reset`. A password you chose, on the page or through the variable, stays, and a new value changes nothing until `config_auth.json` is removed from the `herd-config` volume. The test password never replaces a stored one: on a volume where `make prod` generated a password that was not changed, `make up` signs in with that password, not with `admin123!`, and the page asks you to change it. The generated password is only in the log of the container that made it, and a start that recreates the config container (`make up` after `make prod`, an upgrade) begins an empty log. If you did not note it, set `CONFIG_ADMIN_PASSWORD` in `.env` and start the stack again, or run `docker compose exec config rm /data/herd-config/config_auth.json`, after which the next use stores a password as on a first start.
4. If you used the generated password, you must change it (min 8, max 32 chars) before the config write and apply actions unlock. Until you change it, the generated password stays a working config login for anyone who can read the config container's log, including any log shipper that collects it: that session can read the merged settings (secret values masked) and change the password, which unlocks save and restart. Changing it signs every other config session out, and yours goes on. Either set `CONFIG_ADMIN_PASSWORD` and start the stack again, or change the generated password promptly, and treat the config container's log as sensitive until you do.
5. Fill in the required auth and API-token fields (`AUTH_SECRET_KEY` and `INTERNAL_API_TOKEN`); the database credentials are not on the page, they are set in `.env` only. A blank or `<...>` placeholder `AUTH_SECRET_KEY`, or a set `AUTH_ALGORITHM` other than `HS256`, `HS384`, or `HS512`, is refused with 422 and nothing is written. The superadmin fields are optional; if you skip them, create the first admin account through the UI afterward. The page saves only the settings its schema lists: a save that names any other key is refused with 422 `Unknown settings: <keys>` and writes nothing, and a key placed in `config.json` by hand outside the schema is refused when it is a second spelling of a schema setting (`auth_method` beside `AUTH_METHOD`, or `SECRET_KEY`, the name the services rename `AUTH_SECRET_KEY` to), a `database_url` key in any case, or a key whose lower-cased name is a setting a service reads, such as `DB_POOL_SIZE` (OPS-CONFIG-38): while the file holds one, the editor does not load and every save is refused until it is removed by hand. Only a key that names no setting, such as `POSTGRES_USER`, is carried over unchanged by the next save, unseen in the editor (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md#the-config-page-refuses-a-key-in-configjson)).
6. Click **Save and Restart**. The config service writes `config.json` to the shared Docker volume and asks the `restarter` container to restart the services that read it: the eleven that mount `herd-config:/etc/herd:ro`, in this compose project only (config, traefik, the socket proxy, postgres, nats, the frontend, and Selenium are not restarted; other compose projects on the host are never touched). The config service holds no Docker socket; the restarter, reachable only from the config service on the internal `herd-ctl` network, is one of the two HERD containers that do; the other is the socket proxy, which forwards only Traefik's discovery reads (OPS-GUARD-14) ([ADR 0017](design/0017-config-restart-without-the-docker-socket.md)). If a restart fails, the response's `errors` list names what failed and the exception class only (for example `Cannot connect to Docker: FileNotFoundError` from the restarter, or `Cannot reach the restart service: ConnectionRefusedError` when the restarter is down); the full text is in the restarter's or the config service's log (`docker compose logs restarter config`). A second Save and Restart while one runs answers `A restart is already in progress`.
7. Once containers come back healthy (`docker compose ps`), the login form re-enables and you can sign in as the superadmin, provided the seed created it: a `SUPERADMIN_EMAIL` the seed refuses (not an ASCII address registration accepts, nor an ASCII address of the narrow shape on a reserved or dotless domain (see [ENV_VARS.md](ENV_VARS.md))) or a `SUPERADMIN_PASSWORD` that breaks the registration password rules (8 to 72 characters, no NUL character) creates no account and auth logs one ERROR naming the rule (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md#no-superadmin-account-after-the-first-boot)).

The superadmin fields create an account only while the stack has no superadmin. If `.env` already seeds one (`make init` writes the three `SUPERADMIN_*` values), the first start creates that account and the fields on this page change nothing; to make the superadmin the one you enter here, blank the three `SUPERADMIN_*` lines in `.env` before the first `make up`.

Config-page values take precedence over `.env` for every key that has been saved through the config UI; a `config.json` that exists only from the first-run auto-bootstrap stays subordinate to `.env`, so pure-`.env` operation is unchanged until the first UI save (see the precedence section in `ENV_VARS.md` for the marker mechanics and the escape hatches). The config UI's own password is independent of the app config and is kept in `config_auth.json` on the same volume (step 3 above says where it comes from and when a later `CONFIG_ADMIN_PASSWORD` replaces it). The page asks for a new one while it is a generated password; a password you chose is changed with `POST /api/config/change-password` from a config session, or by removing `config_auth.json`, after which the next use stores one as step 3 says.

The config login limits failed attempts. From a source address's third consecutive failure, that source waits before its next try (1 second, doubling to 60 seconds), and once `CONFIG_LOGIN_MAX_ATTEMPTS` failures (default 20) from any sources fall within `CONFIG_LOGIN_LOCKOUT_SECONDS` (default 300), every login waits that long, including yours. A waiting login gets HTTP 429 with a `Retry-After` header (the page shows `Too many failed login attempts; try again in N seconds` and keeps **Sign in** disabled for that wait, while a wrong password still shows `Invalid config password`), and each wait that begins logs one WARNING line starting `config_login_locked` with the scope and source address (`docker compose logs config`). A successful login clears the counts, and restarting the config service (`docker compose restart config`) clears them too. The source address is the client address Traefik forwards, so if you put another proxy in front of Traefik, configure Traefik's `forwardedHeaders.trustedIPs` for it or every client shares that proxy's address.

## Upgrade path

Before any upgrade, read the `### Upgrading from X.Y.Z` block of each release you are moving past in [CHANGELOG.md](../CHANGELOG.md); it lists the steps that release needs, some of them before the `git pull` below. The paragraphs after the commands describe how the upgrade behaves and the steps of older releases.

On a production host (a stack started with `make prod`):

```bash
git pull     # get the new code
make prod    # rebuild the images and recreate the containers onto them
```

There is no migrate step (issue #1349). Each of the eleven database services brings its own schema to its new release's Alembic head when it starts, inside its startup and before uvicorn answers any request, `/health` included, so its compose healthcheck cannot pass, and the services that wait on it (and Traefik) cannot start, while its schema is older than its code. `make prod` is `docker compose -f docker-compose.yml up --build -d`; that command run by hand does the same, and so does `make up` (or `docker compose up -d`) on a dev stack. A bare `docker compose up -d` also merges `docker-compose.override.yml`, which would recreate a production stack in dev mode: code bind mounts and hot reload, `HERD_FAULT_INJECTION` on, and the dev `WEBHOOK_ALLOWED_HOSTS`. On a dev stack started with `make up`, use the bare `docker compose up -d` (or `make up`) instead.

How the upgrade at start behaves (`herd_common.schema_init.create_all_and_stamp`; OPS-SCHEMA-11 to OPS-SCHEMA-14 in `docs/specs/operations-and-observability.md`):

- A schema stamped behind the head is upgraded with `alembic upgrade head` through the service's own `migrations/env.py`, the code `make migrate-<svc>` runs, in one transaction. The log shows `Service '<svc>': upgrading schema '<schema>' from revision <old> to <head>.` and then `Service '<svc>': upgraded schema '<schema>' from revision <old> to <head>.` No revision in the eleven chains runs outside that transaction; reservations 0006's `ALTER TYPE ... ADD VALUE` runs inside it, which PostgreSQL 16 allows (the new labels cannot be used later in the same transaction, and no later revision uses them).
- A schema at the head (every restart after the first) takes no lock and runs no migration. A fresh volume is created from the models and stamped at the head, as before.
- Two processes starting on one schema (a replica, or a restart racing the first start) do not both upgrade it: the work runs under a Postgres advisory lock per schema (key `herd-schema-upgrade:<schema>`), and the second logs `Service '<svc>': another process holds the startup lock of schema '<schema>'; waiting for it to finish.`, then `Service '<svc>': schema '<schema>' is at revision <head> after the wait; another process did the work.`
- A failed upgrade leaves the schema at its old revision and the service down, with one ERROR line naming the exception's class and never its text: `Service '<svc>': upgrading schema '<schema>' from revision <old> to <head> failed with <class>; the schema is still at revision <old>. The service does not start. ...`. Under `make prod` uvicorn then exits with status 3 and Docker's restart policy starts the container again, which tries the upgrade again and logs the line again on each attempt; under `make up` the dev reloader keeps the container up with its healthcheck failing. Either way the services that wait on it do not start. Fix the cause, then `docker compose restart <svc>` (under `make prod` add `-f docker-compose.yml` after `docker compose`). See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#a-service-does-not-start-upgrading-schema--failed-with-class).
- A schema stamped at a revision the new image's chain does not contain (a newer release migrated it, then the image was rolled back) is refused, not migrated down and not served: `Service '<svc>': schema '<schema>' is stamped at revision <rev>, which is not in this build's migration chain (head <head>): a newer build migrated it. ...`. Before issue #1349 the service started on it with a warning. To roll back across a migration, downgrade the schema with the newer image first (`docker compose -f docker-compose.yml run --rm <svc> alembic downgrade <revision>`), or turn `DB_MIGRATE_ON_START` off for that service to start on it anyway as before (the paragraph after this list says how to set it for one service).
- The healthcheck gives a starting service about 70 to 85 seconds before Docker marks it unhealthy: failed probes in the 10-second `start_period` do not count, then five failed probes 15 s apart do; where in that range the fifth falls depends on when the first counted probe runs. Every database service has the same healthcheck values. An upgrade that takes longer still finishes, and the service turns healthy then, but `docker compose up` has already reported `dependency failed to start` for the services that wait on it; run `make prod` again once it is healthy.
- During its upgrade a service holds two database connections beyond its pool (the lock's and `env.py`'s), closed when the upgrade ends.

To run migrations yourself instead, set `DB_MIGRATE_ON_START=false` in `.env` ([ENV_VARS.md](ENV_VARS.md#schema-upgrade-at-start)). In `.env` it applies to all eleven services, since `docker-compose.yml` passes the one variable to each. To turn it off for one service only, give that service the value in a compose file of your own, for example a `docker-compose.migrate-off.yml` holding `services:`, then `<svc>:`, then `environment:`, then `DB_MIGRATE_ON_START: "false"`, and start the stack with `docker compose -f docker-compose.yml -f docker-compose.migrate-off.yml up -d` (`make prod` reads `docker-compose.yml` alone, so it would turn the setting back on); on a dev stack put the same entry under that service in `docker-compose.override.yml` instead. Startup then never changes a stamped schema and only warns, as before issue #1349: a schema behind the head logs a warning naming both revisions, and one stamped by a newer build logs a warning and starts. The rest of this paragraph and the next applies to that setting only. Upgrade with:

```bash
git pull                                   # get the new code
make build                                 # rebuild images with the new code
docker compose -f docker-compose.yml up -d # recreate containers onto the new images
make migrate                               # alembic upgrade head for every service
```

The order matters. `make migrate` execs into the running containers, and `make restart` (`docker compose restart`, after recreating only a Traefik that predates PR #1240, below) never swaps a container onto a rebuilt image, so migrating or restarting before the recreate would run the OLD image's migration files. Recreate first, then migrate: the exec then sees the new release's migrations. `make migrate` takes no startup lock; with the setting on it finds each started service's schema at its head and changes nothing.

With `DB_MIGRATE_ON_START=false`, run `make migrate` straight after the recreate when upgrading past issue #1501's frozen-wiring warning (execution migration 0022, which adds `reservation_wiring_state.frozen_at` and one index per wiring ledger). Until it runs, every execution statement that loads a wiring state row names the missing column and fails, among them a terminal event's freeze (the event is NAKed and redelivered, and dead-lettered after five deliveries, about 80 seconds after the first delivery at the default `NATS_NAK_BACKOFF_SECONDS`; a terminal event dead-lettered this way leaves that reservation's wiring on the switches, unfrozen and outside the `wiring_frozen_unsettled` warning, until it is replayed, see [Replaying a DLQ message](#replaying-a-dlq-message) below and `DLQ has messages` in [TROUBLESHOOTING.md](TROUBLESHOOTING.md)), a `reservation.wiring_changed` event (activation provisioning and fork saves, which read the freeze first and take the same NAK and dead-letter path), the ledger writes that re-check the freeze, the wiring status read, the manual retry, and the retry tick's frozen check; the tick's warning read fails too and reports `frozen_unsettled_reservations` as `null`. The consumer schema gate does not hold the consumer for a missing column, only for missing tables, so these events are consumed in the window. `make migrate` execs into the running containers, so it cannot run 0022 before the recreate; where the deployment allows it, the safe order is to apply 0022 first with the one-off container named above for a column add, after `make build` and before the recreate (`docker compose -f docker-compose.yml run --rm execution alembic upgrade head`; drop the `-f docker-compose.yml` on a dev stack). The migration adds only a nullable column and indexes that the previous release does not read, and a reservation that ends between the two is frozen with no `frozen_at`, which the warning counts like one that ended before the upgrade. Reservations that ended before the upgrade have no `frozen_at`; the warning counts them as frozen long ago, so wiring they left unsettled is named on the first tick after the migration.

Recreate Traefik when upgrading past PR #1240 (the Traefik static configuration moved from `infra/traefik/traefik.yml` into the `traefik` command in `docker-compose.yml`, and the file was deleted). A Traefik container created before that change still bind-mounts the deleted file, and RESTARTING it, rather than recreating it, fails: Docker recreates the missing mount source as a root-owned directory and the start ends with a `not a directory` mount error, so the gateway is down. Recreating is safe, so after the pull run `make up` (or `docker compose up -d`, or `docker compose -f docker-compose.yml up -d` under `make prod`; for a gate stack left up, `docker compose -p <dir>-gate up -d --no-deps --force-recreate traefik`) BEFORE anything that restarts containers. `make restart` itself now recreates such a Traefik first, but a plain `docker compose restart`, a Docker daemon restart, or a host reboot (Traefik is `restart: unless-stopped`) does not. If the failed start already happened, `infra/traefik/traefik.yml` is a root-owned directory in the checkout; remove it with `sudo rmdir infra/traefik/traefik.yml` (it is empty) and recreate Traefik. Until it is removed it also fails `tests/unit/test_gateway_ports_guard.py` and blocks checking out an older commit, which needs a file at that path.

Rebuild, and fix the config volume's owner once, when upgrading past issue #1326 (the config service runs as a non-root user and Save and Restart goes through the `restarter` container). `make up` or `make prod` builds the restarter and recreates the config service without the Docker socket; `make restart` swaps no image and does neither. A `herd-config` volume an earlier release created holds files owned by root, which the config service can read but not write: it logs one error line naming the fix, and every save answers 503 `The config data directory is not writable; the config service log names the one-time fix`, as does a sign-in while the stored password is one the service has to replace ([step 3](#option-b-use-the-config-ui) above). Run once, with the stack up or down:

```bash
docker compose run --rm --no-deps --user root config chown -R appuser:appuser /data/herd-config
```

Under `make prod` add `-f docker-compose.yml` after `docker compose`; for a gate stack add `-p <dir>-gate`. A volume created by this release needs nothing.

Recreate Traefik, which starts the socket proxy, when upgrading past issue #1424 (Traefik reads Docker through the `socket-proxy` container on the internal `herd-sock` network and no longer mounts the Docker socket). `make up` or `make prod` (or `docker compose up -d`) pulls `wollomatic/socket-proxy`, creates `herd-sock` and `socket-proxy`, waits for the proxy's health check, and recreates Traefik on its new definition; `make restart` swaps no definition, so it restarts the old Traefik, which still mounts the socket. A host without registry access needs the image loaded first. After the upgrade, `docker compose ps socket-proxy` shows it healthy, and `docker compose logs socket-proxy` shows a `blocked request` warning for `HEAD /_ping` each time Traefik's Docker provider connects: that is expected, the proxy allows GET only and Traefik's Docker client then sends the same ping as a GET. Any other `blocked request` line means Traefik asked for something discovery has not needed before; see [TROUBLESHOOTING.md](TROUBLESHOOTING.md), "Every path answers Traefik's `404 page not found`, or the stack waits on `socket-proxy`".

Check `AUTH_SECRET_KEY` and `AUTH_ALGORITHM` when upgrading past the access-token settings validation: every service except config refuses to start while `AUTH_SECRET_KEY` is unset, blank, still a `<...>` placeholder, or not usable as an HMAC key, or while `AUTH_ALGORITHM` is anything but `HS256`, `HS384`, or `HS512`, and the log line names the variable. Fix the value in `.env`, or in the config UI if a configuration was saved there. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#services-crash-loop-on-startup).

Check outbound webhook subscriptions when upgrading past the webhook destination rule: a subscription whose `target_url` host resolves to a loopback, private, or other non-public address now records `failed` deliveries with `destination not allowed` and is not sent to. Under `make prod`, `WEBHOOK_ALLOWED_HOSTS` is empty; name each internal receiver there (a hostname or a CIDR) before upgrading, or re-register it at a public address. See [EXTERNAL_API.md](EXTERNAL_API.md#destination-rule).

Recreate cabling before, or together with, execution when upgrading past ADR 0019 phase 1 (shared links and protected ports; cabling migrations 0016 and 0017). Execution reads `GET /internal/protected-ports` from cabling before every wiring pass and manual port action: until cabling answers that route, every wiring pass whose fork names a device is deferred and dead-lettered at its fifth delivery, the retry channels drive no build, and a manual port action answers 503. The terminal teardown does not read the route. `make prod` recreates both together, so this matters only when services are upgraded one at a time. Cabling in turn calls execution (`EXECUTION_SERVICE_URL`) before it makes a connection shared.

Recreate cabling before, or together with, execution when upgrading past issue #2283 too. Execution applies a reservation's wiring only from a fork read that says its wires are keyed by line (`wires_keyed_by_line`, WIRE-ORDER-6), which an older cabling does not send: until cabling is upgraded every `reservation.wiring_changed` is deferred with nothing driven and dead-lettered at its fifth delivery, and the retry channels drive no build. The wiring lag sweep applies what was deferred once cabling answers, with no replay, when at least one execution replica runs the wiring retry channel (`WIRING_RETRY_ENABLED=true`, the default). With it off everywhere, the reservation's next Commit applies it, or a replay. Until then the Wiring tab goes on showing the last applied version with no warning; execution logs `nats_message_nak`, then `nats_dlq_exhausted`, with the text `cabling does not key the wires by line`. The terminal teardown does not read the fork.

If more than one execution replica runs, stop them all before the first one of the new release starts, so that only the new release applies wiring. There is nothing else to do for reservations that are active during that upgrade: execution applies each live reservation's current wiring once (WIRE-LAG-5). A migration makes each one's version due, drives nothing itself, and, when it runs at the service's start, logs one INFO line with the action `wiring_due_once_after_upgrade` and the number of reservations. The wiring lag sweep then applies them, at most five per `WIRING_RETRY_INTERVAL_SECONDS` (60 by default) on each replica that runs the retry channel, the oldest saved first, so 100 reservations take about 20 minutes and 1,000 about three and a half hours. It logs `wiring_lag_reconciled` at INFO for each, once, with `last_applied` one below `fork_version`. A connection that execution has recorded as drawn gets no driver call. A reservation whose fork cannot be read is left as it is and tried again at the next tick (`wiring_lag_reconcile_deferred`, at DEBUG); any other failure is logged as `wiring_lag_reconcile_failed` and tried again after a wait of up to an hour. Until its turn a reservation's Wiring tab shows a version one lower than the one last applied. A connection whose attempts are at the retry limit (`WIRING_RETRY_MAX_ATTEMPTS`) is not tried by it: "Retry failed" in the Wiring tab tries it, as after any Commit. With `WIRING_RETRY_ENABLED=false` on every replica no sweep runs, and each reservation's next Commit applies its wiring.

Recreate user-profile before, or together with, notifications when upgrading past issue #2385. A save of the notification settings reaches user-profile in a field, `notification_switches` (OPS-PREF-17), that an older user-profile ignores: until it is upgraded, a save is answered 200 with the settings as they were, the Settings page says `Preferences saved` and shows the old choices, and nothing is stored. No stored choice is lost; save again once user-profile runs the new release. `make up`, `make prod`, and `docker compose up -d --build notifications` replace user-profile first and wait until it is healthy, so this matters only when notifications is recreated alone (`--no-deps`) or user-profile alone is rolled back. An older notifications over the new user-profile works as before the upgrade.

Issue #2425 sets no order between cabling and reservations (cabling migration 0018 adds one empty table, `fork_canvas_marks`), but reservations revision 0027 does: cabling first (below). Until both have #2425, live-edit canvas writes are stored in the order they arrive, as before. Where the two run on different hosts, keep their clocks within 3 seconds of each other, less the time a commit takes: cabling refuses a live-edit write once the time reservations set for it has passed on cabling's clock (RES-FORK-26).

Decide what to do with older refused configure runs when upgrading past issue #1457. A `configure` run whose configuration failed schema validation stored a refusal that could quote the refused configuration, credentials included (a vtysh line with `neighbor ... password ...`), and that text is still in the run's `error`. The upgrade rewrites no row; instead execution withholds the old text whenever it answers a run (CFG-RUN-8): the run list, the run detail, and so the assistant's `list_executions_for_reservation` tool get `device '<name>': config failed schema validation (details withheld; recorded before values were removed from these messages)`. That covers the API and the assistant only, not a direct database read, a backup, or the log lines below. The old text reads `config failed schema validation:` followed by the library's message, the new text `config failed schema validation at <path>:` followed by the rule, so this finds the old rows (run it in `docker compose exec postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"`; under `make prod` add `-f docker-compose.yml` after `docker compose`):

```sql
SELECT id, created_at, reservation_id
FROM execution.execution_runs
WHERE action = 'configure'
  AND status = 'FAILED'
  AND error LIKE '%: config failed schema validation: %';
```

To remove the quoted text and keep the rest of each row, run the same predicate as an update. It cannot be undone, so take a backup first if the text matters to an investigation:

```sql
UPDATE execution.execution_runs
SET error = regexp_replace(
  error,
  ': config failed schema validation: .*$',
  ': config failed schema validation (text removed after issue #1457)'
)
WHERE action = 'configure'
  AND status = 'FAILED'
  AND error LIKE '%: config failed schema validation: %';
```

Two copies outside the run rows can also hold it. Inventory's apply-job rows never stored this text (issue #1093), but inventory's warning log line `config apply: execution answered HTTP 422: <body>` from before the upgrade can, until Docker's log rotation drops it. And an assistant tool result is stored with its conversation in `ai_orchestrator.assistant_messages.content_blocks`: a run list the assistant read before the upgrade stays there until the conversation has been idle for `ASSISTANT_CONVERSATION_TTL_HOURS` (24 by default, longer while the purpose-classification exemption in [ENV_VARS.md](ENV_VARS.md) keeps it), when the hourly sweeper deletes it.

Since issue #1464 the assistant masks the stored configurations and run rows its tools relay to the model provider (AI-TOOL-12 in `docs/specs/ai-features.md`), and the credential mask for stored run arguments is wider: keys with a keyword part (`pre_shared_key`, `tacacsKey`), keywords with `:` or `=` attached, JSON held in a string, JSON-escaped text, XML elements, Python reprs, URL passwords, and the keywords `authentication`, `auth`, `phash`, `psk`, `token`, and `bearer`. The upgrade rewrites no row. A conversation the assistant had before the upgrade keeps its unmasked tool results in `ai_orchestrator.assistant_messages.content_blocks` until it is swept as above, but every later turn masks them again before resending them (AI-TOOL-13). Its earlier assistant replies are resent as written: one that quoted a credential goes to the provider again on each later turn of that conversation, and through purpose classification's transcripts when that is on, until the conversation is swept (24 hours idle by default, longer while the purpose-classification exemption keeps it). To end that sooner, delete the affected conversations; what the provider already received cannot be recalled. A run stored before the upgrade whose arguments hold something only the wider mask catches keeps it in clear in its row: execution's run reads answer it as stored, and only the assistant's tools mask it on read. If such a run was masked for another line, its retry may now be refused with 409 because its config version no longer masks to the stored copy; a run whose configuration holds nothing the wider mask newly matches retries as before. Start a new run instead.

After the recreate, the admin-only About page (Administration, then About) is the fastest way to confirm every service actually landed on the new build: a row marked "differs" or "unreachable" names the service that still needs a rebuild. See `docs/ADMIN_HANDBOOK.md`.

Since issue #593, `make build` installs every service's third-party dependencies from the workspace `uv.lock` (each Dockerfile runs `uv export --frozen --package <svc>` and installs that requirements file verbatim), not by resolving fresh from PyPI at build time. A checkout with a stale `uv.lock` (a `pyproject.toml` dependency bump with no matching `uv lock` run) fails the build outright, the same failure `uv lock --check` reports for a host install; run `uv lock` and rebuild.

Alembic migrations are per-service (one migration chain per database schema). On a brand-new stack, tables auto-create on startup via `create_all` and the schema is stamped at the Alembic head. Once a schema carries that stamp, startup never runs `create_all` again (issue #419): the schema evolves only through Alembic, which each service runs itself at start (above). With `DB_MIGRATE_ON_START=false` the rest of this paragraph applies. Between the recreate and the migrate, a service whose new release adds a table boots without it and logs a warning naming the stamped revision and the new head; `make migrate` creates the table, and the warning clears on the next restart. A new COLUMN is different: a release that adds a column to a table a service reads at startup is not bootable until `make migrate-<svc>` has run, because the startup read names the column the stamped schema still lacks and the service exits with `column <table>.<name> does not exist`. Under `make up` the dev reloader keeps the crashed container alive, so `make migrate-<svc>` (a `docker compose exec`) still works; then `docker compose restart <svc>`. Under `make prod` there is no reloader and the container crash-loops, so `docker compose exec` races the restarts: run the migration in a one-off container instead, `docker compose -f docker-compose.yml run --rm <svc> alembic upgrade head`, then `docker compose -f docker-compose.yml restart <svc>`. Auth's own startup seed reads only ids since issue #1261, so a release that adds a column to `users` no longer stops auth from booting before the migrate. The event consumers are gated on that same missing-tables signal (issue #463): execution, notifications, integration, and reservations (its activity consumers) hold their NATS consumer start while model tables are missing, so events in the window stay pending on the stream instead of dead-lettering, and the deferred consumer starts automatically once `make migrate` creates the tables, with no container restart needed.

If a migration fails mid-flight, the service stays down and its schema stays at the revision it had: the upgrade runs in one transaction. Fix the cause, then restart the service (with `DB_MIGRATE_ON_START=false`, re-run `make migrate-<service>` for just that one).

The revision notes below name `make migrate-<svc>`, which is how they were applied before issue #1349; the same revision now runs when that service starts on the new image, so a step a note puts "before" or "after the migration" happens at that service's start.

`make migrate-inventory` revision 0022 (issue #1053) adds `hypervisors.device_group_id`
and leaves it null on every existing hypervisor, which means admins only: after the
upgrade, non-admins cannot see or book any dynamic template until an admin sets
**Bookable by device group** on each hypervisor (Administration, then Hypervisors).
`make migrate-reservations` revision 0017 (issue #997) adds
`reservations.provision_started_at`; rows that predate it have no stamp, and the
provisioning backstops measure those from `updated_at` as before.
`make migrate-reservations` revision 0018 (issue #1522) is a one-time data pass:
every `reservations.pending_fork_prune_device_ids` holding the JSON literal `null`
or an empty list becomes SQL NULL, so the expiration sweep stops selecting
reservations with no pending fork prune and reaches the ones that have one. It is
safe to rerun, and `downgrade` is a no-op. Restart or rebuild the reservations
service onto the new code before the migration or right after it: a process still
running the previous code writes the JSON `null` form again on its next clear (the
dev reloader does not fire on a git-driven file swap, so `docker compose restart
reservations`). From this version the expiration sweep also repairs such a marker,
and any corrupt one, to SQL NULL: the reconciler repairs up to 20 such markers per
tick, oldest first, so a backlog of n drains in ceil(n/20) ticks instead of occupying
the batch forever (more ticks if older real markers whose prune keeps failing hold
some of the 20 places; since revision 0020 each of those holds a place once per round,
so s of them add at most ceil(s/20) ticks).
`make migrate-reservations` revision 0020 (issue #1528) adds
`reservations.pending_fork_prune_attempted_at`, nullable with no default, so Postgres
adds it without rewriting any row. The expiration sweep's pending-prune step stamps it
on each reservation it takes and orders its batch by it, never-stamped rows first, so
reservations whose fork prune keeps failing no longer hold every batch (RES-FORK-17 in
`docs/specs/reservations.md` states the bound). Rows that predate it read NULL and
are taken first. With `DB_MIGRATE_ON_START=false`, like any column add, the reservations
service's reads of the table fail on the missing column from the recreate onto the new
image until the migration runs, so run it right after (the upgrade order above).
`make migrate-reservations` revision 0027 adds `reservations.device_set_number` with the
constant default 0, and `make migrate-cabling` revision 0019 adds the empty table
`fork_device_sets`; neither rewrites a row (RES-FORK-28, TOPO-ORDER-3). Upgrade cabling
before reservations, and stop the old reservations process before the new one starts: only
the new one raises the number. Until cabling is upgraded, an edit of an active reservation's
devices answers 503 and changes nothing, and so does a booking that names the revision of its
topology, as every one made from an upgraded topology editor does (issue #2427,
RES-TOPO-8); saves, other bookings, and releases go on. Once both are
upgraded, run the housekeeping step below ("Wires of devices a reservation no longer holds").
`make migrate-cabling` revision 0020 adds the empty table `fork_instances` (issue #2652). Upgrade
cabling before reservations: an older cabling ignores the instances a fork create names, and they
are drawn at the first read of the fork after it is upgraded. Nothing else is to be done: the
instances of a live reservation are drawn in its topology when it is next opened, or by the
expiration sweep, five reservations a tick. Reload a browser tab that was open during the
upgrade: a commit from the page of the release before is refused when its canvas lacks an
instance (TOPO-INST-7), and nothing is destroyed.
`make migrate-reservations` revision 0028 adds the empty table `owed_releases` (issue #2384):
the devices whose release inventory has not taken yet, which the expiration sweep repeats.
It rewrites nothing. A reservations process that predates it stores none, so a release that
fails there is lost as before. Devices an earlier release left `RESERVED` are found with the
housekeeping step below ("Devices left RESERVED with no reservation"). To see what is owed at
the moment: `SELECT * FROM reservations.owed_releases ORDER BY owed_at`.
`make migrate-inventory` revision 0029 adds `devices.status_write_number` with the constant
default 0, and `make migrate-reservations` revision 0029 adds the empty table
`status_write_counter`; neither rewrites a row (issue #2533, INV-STATUS-15, RES-HOLD-14).
Reservations numbers its writes of a device's status, and inventory changes nothing for one
that comes after a newer one. Upgrade inventory before reservations, as `make up` does, and
stop the old reservations process before the new one starts. Beside an inventory that is not
upgraded yet nothing is refused, but reservations keeps every release owed, writes up to 20 of
them again on a tick, and logs `device_status_write_unconfirmed` for each write; both end on
the first tick after inventory is upgraded. If the line goes on, inventory is still the earlier release:
upgrade it. When one of the two schemas is restored from an older backup than the other, the
numbers need no care: a write that meets an older, higher number is made again above it
(RES-HOLD-14). The statuses need a look. A device that a reservation in `PENDING_PROVISION` or
`ACTIVE` has and that shows `AVAILABLE` reads `RESERVED` within a tick, but one that shows
`RESERVED` and that no such reservation has, because the restored schema is from before the
booking or before its end, stays so. The query of "Devices left RESERVED with no reservation"
below lists those devices; set each `AVAILABLE` as that step says.
`make migrate-reservations` revision 0030 (issue #2553) adds
`reservations.booked_topology_version_id`, nullable with no default, so Postgres adds it
without rewriting any row: the topology version a booking that names a revision and starts at
once was judged by, which its drawing is made from (RES-TOPO-9). Earlier rows read NULL, and a
reservation that still waits for its drawing then takes the topology's newest version, as
before. Upgrade cabling before reservations: an older cabling makes an empty drawing where the
new one refuses because the topology was deleted. With `DB_MIGRATE_ON_START=false` run it
right after the recreate, as for revision 0020.
`make migrate-inventory` revision 0030 (issue #2621) adds `device_templates.created_by`, nullable
with no default, so Postgres adds it without rewriting any row: the account that created a
template (INV-TPL-30). Templates stored before read NULL and stay so; nothing says who created
them. An inventory of the earlier release that still runs beside the migrated table stores NULL
for each template it creates, so stop the old process before the new one starts. With
`DB_MIGRATE_ON_START=false` inventory's reads of templates, and of the devices and ports that use
them, fail on the missing column from the recreate onto the new image until the migration runs, so
run it right after.
`make migrate-ai-orchestrator` revision 0008 (issue #2557) adds `assistant_conversations.turn_id`
and `turn_held_until`, nullable with no default, so Postgres adds them without rewriting any row
(AI-CONV-14). Revision 0009 (issue #2608) adds five columns to `device_plans`, the table revision
0007 creates, and fills in the counts of the plans already stored; an open plan can still be
confirmed afterwards. Revision 0010 (issue #2622) adds `device_plans.steps`, nullable with no
default, so no row is rewritten; a plan confirmed before it reads as it did. With
`DB_MIGRATE_ON_START=false` run them right after the recreate: until
then a further question in a stored assistant conversation, and every read of a device plan, fail
on the missing columns.
`make migrate-secrets` revision 0003 (issue #1650) adds `secrets.managed_by` and sets it
to `integration` on every existing secret whose name starts with `webhook-signing-key-`
(exactly and case sensitively). The secrets service runs it when it starts on the new
image, and integration waits for secrets to be healthy; inventory does not, so `make prod`
can start the new inventory before the new secrets. With `DB_MIGRATE_ON_START=false`,
recreate the secrets service onto the new image and run
the migration before recreating integration and inventory: until it runs, every secrets
route that reads a secret row fails on the missing column. A new integration or
inventory against the old secrets image answers 503 for webhook registration and delete,
and for a hypervisor registration or an update that changes its secret, endpoint, or
type; deliveries keep working. Between the secrets recreate and the migration, deliveries
fail and are redelivered. Between the secrets upgrade and their own, the old integration
answers 503 for webhook registration and 409 for webhook delete, and the old inventory
does not read `managed_by`, so register no hypervisor until inventory is upgraded. The
downgrade drops the column, and with it the record of which rows were managed.

`make migrate-cabling` (part of a plain `make migrate`) includes a one-time data
scrub (revision 0013, hardening): every stored canvas across `topologies`,
`topology_versions`, `reservation_fork`, `fork_versions`, and
`topology_templates` has each device node's `data.device` reduced to the fixed
allowlist described in `docs/ARCHITECTURE.md`'s "Device node persistence"
section, removing `field_data` and anything else outside it. It is batched and
idempotent (a rerun, or a database this revision has already touched, is a
no-op), and `downgrade` is a no-op by design: the stripped data is not
recoverable.

`make migrate-execution` revision 0037 is a one-time data pass over the `execution_runs` of
Hypervisor recipes: in the `output` of each, every value under `field_data` reads
`***REDACTED***`, the form a run has when its template does not name its fields (DYN-CTX-7
of `docs/specs/dynamic-resources.md`). It needs no step, takes no table lock, and writes no
other run. It is one transaction, and a service that migrates when it starts answers its first
request after it: 100,000 such runs beside 1,000,000 others took about ten seconds on one host.
Its log line has the action `recipe_run_outputs_follow_the_rule` and the number of rows
written. An instance's address and other attributes are on its device in inventory while the
instance exists. The downgrade is a no-op.

### L2 memberships left by an earlier release

A VLAN join is recorded in a membership row before the switch is asked for it (WIRE-L2-9 of
`docs/specs/provisioning-and-wiring.md`). The upgrade that brings this rule, execution
migration 0036, also reads the `execution_runs` history: each port that wiring joined to a
VLAN, that no later successful `remove_from_vlan` run took out of it, and that no row of the
reservation and no live membership of another one names in that VLAN gets a row.

Before the upgrade, stop every execution container, the health poller replicas included
(`docker compose stop execution`, and the same for any replica you added), then build and
start the new release as above. Execution's old code must not run beside the migrated tables,
since it does not follow the rule.

After it, read one line of the execution log, action `l2_rows_written_from_runs`:

- `to_join`: rows of live reservations. The first retry ticks ask the topology of the
  reservation and join the port, or remove it when the topology no longer has it.
- `to_remove`: rows that owe one removal, among them the joins of ended reservations that were
  still pending. The retry ticks drive it. A port that was out of the VLAN already costs one
  call, which changes nothing.
- `without_allocation`: ports the migration writes no row for, because the reservation has no
  allocation of that number.

The rows are listed on each reservation's Wiring tab under "L2 VLAN memberships", with the last
error `join found in the run history at an upgrade; its result is not recorded` or `the port's
join on this VLAN allocation landed or may have landed; pending removal from its number`, and
leave it, or read `ACTIVE`, as the retry finishes them: at most `WIRING_RETRY_BATCH_SIZE` of
them each `WIRING_RETRY_INTERVAL_SECONDS`. With all three counts at 0 there is nothing to do.
A row that is still `FAILED` after that is a removal or a join the switch refuses: its last
error says why, and the next section says what ends it.

The history does not hold a run that was deleted, nor does the migration count a join made by
hand through `POST /api/execution/execute`. When `without_allocation` is above 0, or runs were
deleted, compare the VLANs each switch shows a port in with the numbers the Wiring tab lists
for it, and bring the switch in line with the tab through its own CLI.

A failed removal keeps its own row on its VLAN allocation until the retry removes the port. A
later join of the port on another allocation records a row of its own beside it, and the Wiring
tab then shows both rows for the port; a join on the same allocation, which stays assigned while
the removal is owed (next section), takes the row back. When that join fails and a cable
change then moves the port's next join to another allocation of the reservation, the row
owes the removal again, with the last error `the port joins on another VLAN allocation;
pending removal from this one`, and the retry drives it.

A row intended `RELEASED` can also show the last error `the port's join on this VLAN
allocation landed or may have landed; pending removal from its number`. The port joined on
another allocation of the reservation, or a fork save dropped it, while this join had
reached the switch or may have. The row owes one removal, and the retry drives it: below the
attempts cap there is nothing to do. When the removal cannot be driven because of the
switch's driver package, its template, or its field data, the last error starts with that
reason (`recorded hop unresolvable: ...`) and ends with the sentence above, and no retry
drives the row. Mend the cause first. If the reservation is still active, the removal is then
driven when it ends; if it has already ended, run the admin re-drive (the table in the next
section). The row is `RELEASED` once the removal succeeds, and leaves the tab.

### VLAN numbers held by a failed membership

A VLAN allocation stays assigned while a `FAILED` membership row names it. A row intended
`RELEASED` still owes the removal of its port from the allocation's number (a failed
leave, a failed teardown removal, a join the switch was still being asked for when the
reservation ended); a row intended `ACTIVE` is a join that was started or has failed, and has
not succeeded yet. The release of the allocation waits until
no such row names it, its VLAN stays defined until then, and allocation does not assign
the number to another reservation in the same cabling component meanwhile. A reservation
holds one number per allocation it has there, normally one per component, however many of
its ports failed. What an operator sees while a number is held:

- The reservation's Wiring tab (and `GET /api/reservations/{id}/wiring-status`) lists
  the row under "L2 VLAN memberships": `FAILED`, with its intended state, VLAN number,
  attempts, and last error.
- The execution log has one INFO line with action `vlan_release_held_for_failed_row`
  and the `vlan_assignment_id` each time a pass that removed a port from the allocation,
  tried to, or settled such a removal with no driver call keeps it (for an owed removal,
  on each retry tick that drives the row and fails). A held allocation that no such pass
  touched has no line.
- From an hour after the reservation ended, the retry tick's `wiring_frozen_unsettled`
  WARNING line counts it, the row in `l2_rows` and the allocation in
  `l2_allocation_rows`, and repeats at most once an hour while nothing changes
  (`docs/TROUBLESHOOTING.md`).

What ends the hold depends on the row:

| Row | What frees the number |
|---|---|
| Intended `RELEASED`, attempts below `WIRING_RETRY_MAX_ATTEMPTS` | The retry tick's or a manual retry's removal succeeding: the row is `RELEASED`, then the allocation, and the VLAN is deleted where HERD created it. Or a settlement with no driver call, when another membership holds the port in the same VLAN number. A membership of the port in another number changes nothing: the removal is driven, and by the driver contract it touches only the VLAN it names (`docs/DRIVERS.md`). |
| Intended `RELEASED`, attempts at the cap | A manual retry; the tick no longer drives the row. |
| Intended `RELEASED`, pinned by a broken driver package, a missing template, or withheld field data | Once that is fixed and the reservation has ended, the admin re-drive (`POST /api/execution/reservations/{id}/wiring/redrive-pinned-releases`). On a live reservation, a fork save that puts the port back on the same allocation and a later one that removes it. A row whose last error ends with `pending removal from its number` is also driven when the reservation ends, if the cause is fixed by then. |
| Intended `RELEASED`, its `last_error` says the switch was not found | Once the reservation has ended, an admin settles the row by hand ("Settling a wiring row by hand" below). Until then the number stays held in a component only while another switch of the allocation is in it. |
| Last error `join started; its result is not recorded yet` (intended `ACTIVE`) or `removal from the VLAN started; its result is not recorded yet` (intended `RELEASED`) | The switch is being asked for the port now, and the Wiring tab reads `CONNECTING` or `DISCONNECTING`. When the pass ended without a result (the process stopped), what the switch did is not known, and the first retry tick after the pass's claim drives the port again, at the attempts cap too: at the defaults at most 7 minutes after the start of a join and 5 after that of a removal, and one `WIRING_RETRY_INTERVAL_SECONDS`. |
| Intended `ACTIVE`, live reservation | A fork save without the port, which removes the port from the number, or one whose join takes another allocation of the reservation, which turns the row into an owed removal, the first line of this table. At the attempts cap the tick stops trying the join; a manual retry or a fork save still drives it. With a pinned reason only a fork save that keeps the port drives it, once the cause is fixed; a save without the port leaves the row as it is. |
| Intended `ACTIVE`, ended reservation | The end of the reservation turns such a row into an owed removal, the first line of this table. A row another pass was driving at that moment waits for the end of that pass's claim, at most 7 minutes at the defaults, and is then removed by the retry. A row with a pinned reason is left as it is, and no HERD channel drives it: the number stays held until an admin settles the row by hand ("Settling a wiring row by hand" below). |

A fork save that puts the port back ends the owed removal; the number stays assigned to
the reservation. When that join succeeds the row is `ACTIVE`; when it fails the row stays
`FAILED`, now intended `ACTIVE`.

The manual retry is "Retry failed" in the Wiring tab of an active reservation, or
`POST /api/reservations/{id}/wiring/retry` as the owner or an admin for an active or
ended one. Run it when the switch answers again.

Allocation refuses only when every number from 2 to 4094 in the component is in use or
held, so a few held numbers do not stop new reservations. When it does refuse, in a fork
save or in a retry, only the ports that needed the number fail: each has a `FAILED` row in
the Wiring tab with `no free VLAN number in the switch's cabling component` and no VLAN
number, or, when an earlier join of the port failed, the number of that join. Everything else
of the save is applied, its removals, its ports in other cabling components, and its routes;
the applied fork version moves to that save, and nothing is dead-lettered. No switch is asked
for a port when it is refused, so the refusal adds nothing to remove when the reservation
ends; a port that an earlier join failed on is removed from that join's number then. Each
pass logs one warning per port it was assigned no number for, with action
`wiring_save_allocation_refused` in a save and `wiring_retry_allocation_refused` in a retry,
also when it then records nothing on the row because another pass holds the row or has written
it since. Each refusal recorded on the row counts one attempt.

A refused port is tried for a limited time: once a minute at the defaults, until the row has
`WIRING_RETRY_MAX_ATTEMPTS` attempts, about ten minutes after the save. A number freed in that
time is used by the next tick. After it nothing in HERD tries the port again, also when a
number is freed later, and the applied fork version already equals the saved one, so the lag
sweep has nothing to apply either. The row stays `FAILED` with its attempts at the cap; the
Wiring tab shows the attempts and does not say that the tries have ended. Free a number (end a
reservation in the component, or settle a held number as the table above says), then press
"Retry failed" in the reservation's Wiring tab; a fork save that keeps the port joins it too.
To list the ports that wait for that (use your own cap for 10):

```sql
SELECT reservation_id, switch_device_id, port, attempts
FROM execution.l2_port_assignments
WHERE status = 'FAILED' AND intended = 'ACTIVE' AND attempts >= 10
  AND last_error = 'no free VLAN number in the switch''s cabling component'
ORDER BY reservation_id, switch_device_id, port;
```

After upgrading past this change, numbers released by an earlier release while a row
still owed a removal from them are held from the first start: the allocation step counts
them as in use, as it does a number a row reads `ACTIVE` on. Nothing is changed in the
stored rows and the upgrade itself drives no removal; the retry tick goes on driving the
`FAILED` rows below the attempts cap, as before. To list the rows whose allocation is
`RELEASED`, run against the stack's database (for example
`docker compose exec postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"`):

```sql
SELECT p.reservation_id, p.switch_device_id, p.port, v.vlan_id, p.status, p.attempts, p.last_error
FROM execution.l2_port_assignments AS p
JOIN execution.vlan_assignments AS v ON v.id = p.vlan_assignment_id
WHERE v.status = 'RELEASED'
  AND (p.status = 'ACTIVE' OR (p.status = 'FAILED' AND p.intended = 'RELEASED'))
ORDER BY p.reservation_id, p.switch_device_id, p.port;
```

A row that reads `ACTIVE` on a live reservation asks nothing of you: it holds the number until
a fork save drops the port or the reservation ends. On a reservation that has ended already,
follow step 3 of `wiring_frozen_unsettled` in `docs/TROUBLESHOOTING.md`.
For each reservation the query lists with a `FAILED` row, run the manual retry once the switch
answers, as above.
The retry removes the port from the number and settles the row, and the row then no
longer holds the number. Run the query again to confirm: a settled row is not listed. A
row whose `last_error` says its switch was not found stays listed until an admin settles it
by hand, as below; the
number stays held in a component only while another switch of the allocation is in it. A
row with another pinned reason stays listed until the step the table above gives for it.
Do not set an allocation back to `ACTIVE` by hand: allocation status moves only from
`ACTIVE` to `RELEASED`.

### VLANs that stay defined on a switch

HERD asks a switch to delete a VLAN when the VLAN's allocation is released, and only on a
switch where HERD recorded that it created it. No delete runs on any switch of the allocation
when another live allocation of the number is in the cabling component of one of them, when a
membership row on one of them keeps the number in use through another allocation, or when
cabling cannot answer; one switch's delete can also fail or be stopped by an inventory read.
The VLAN then stays defined there, and nothing asks again
(`docs/specs/provisioning-and-wiring.md`, WIRE-VLAN-11, WIRE-VLAN-12, and section 13). It holds
nothing once the release's deletes are over (WIRE-VLAN-14): the number can be assigned, and a later reservation given it joins its ports to the
VLAN as it is and leaves it defined at its own end. It stays until someone removes it.

To list the VLANs HERD recorded that it created and has no delete of, where nothing uses the
number on the switch now:

```sql
SELECT a.vlan_id, s.switch_id, max(a.released_at) AS released_at
FROM execution.vlan_assignments AS a
CROSS JOIN LATERAL json_array_elements_text(a.created_switch_ids) AS s(switch_id)
WHERE a.status = 'RELEASED'
  AND (a.number_held_until IS NULL OR a.number_held_until <= now())
  AND NOT EXISTS (
    SELECT 1 FROM execution.vlan_assignments AS b
    WHERE b.vlan_id = a.vlan_id AND b.status = 'ACTIVE'
      AND (b.switch_device_ids::jsonb ? s.switch_id OR b.defined_switch_ids::jsonb ? s.switch_id))
  AND NOT EXISTS (
    SELECT 1 FROM execution.l2_port_assignments AS p
    JOIN execution.vlan_assignments AS c ON c.id = p.vlan_assignment_id
    WHERE c.vlan_id = a.vlan_id AND p.switch_device_id::text = s.switch_id
      AND p.status <> 'RELEASED')
  AND NOT EXISTS (
    SELECT 1 FROM execution.execution_runs AS d
    WHERE d.device_id::text = s.switch_id AND d.action = 'delete_vlan' AND d.status = 'SUCCESS'
      AND d.input_params->>'dry_run' IS DISTINCT FROM 'true'
      AND d.input_params->'method_kwargs'->>'vlan_id' = a.vlan_id::text
      AND d.created_at > a.released_at)
GROUP BY a.vlan_id, s.switch_id
ORDER BY s.switch_id, a.vlan_id;
```

The list can name a VLAN that is gone from the switch, by hand or by a delete whose result HERD
did not record, and it does not name one whose creation HERD did not record (WIRE-VLAN-8). Look
at the switch first; when the VLAN is there and has no port in it, remove it with the switch's
own CLI. Execution's `Skipping delete_vlan for VLAN <n>` line and the `vlan_delete_*` lines
(`docs/TROUBLESHOOTING.md`) say why a delete did not run.

### Settling a wiring row by hand

An ended reservation can keep a `FAILED` wiring row that HERD drives no more: its switch was
deleted from inventory, or a build is still pending after the reservation has ended. An admin
checks the switch and settles the row, on any layer (L1, L2, L3). HERD drives no removal for it and
believes what the admin says, so the check comes first. It is an API call; the web UI has no
control for it.

1. Wait until an hour after the reservation ended. The Wiring tab does not say when HERD has
   finished releasing the wiring, and the hourly `wiring_frozen_unsettled` line lists only the
   ten reservations that ended last. The call does not refuse a row HERD would still drive,
   and HERD drives no removal for a row once it is settled.
2. Read the row with `GET /api/reservations/{id}/wiring-status`: its `id`, `layer`, switch,
   ports, VLAN number, `intended`, `retryable`, `attempts`, `last_error`, and `settle_token`.
   HERD can still remove a row that is intended `RELEASED` and `retryable`: below
   `WIRING_RETRY_MAX_ATTEMPTS` attempts the retry tick drives it, and from then on a manual
   retry does ("VLAN numbers held by a failed membership" above). Settle such a row only when
   that cannot succeed.
3. Check the switch, unless it is gone for good. L1: the two ports are not cross-connected.
   L2: the row's port is not in the row's VLAN. A row intended `ACTIVE` is a join HERD never
   saw confirmed, and it may have landed: look at the port itself. A row with no VLAN number
   names no VLAN to check. L3: the routes are not installed. Remove what is left. Do it
   before step 4, which can delete the VLAN and lets HERD assign its number to another
   reservation.
4. Settle the row:

   ```
   POST /api/execution/reservations/{id}/wiring/{layer}/{row id}/settle
   Authorization: Bearer <admin-token>
   Content-Type: application/json

   {"reason": "port 0/0/1 is out of VLAN 300, checked on the console",
    "settle_token": "<from step 2>"}
   ```

   The reason is kept on the row with your user id, and the reservation's owner can read
   both. The row's earlier error is kept behind them; the whole text is at most 2,000
   characters, and only that earlier error is cut.

What the answer says:

| Answer | Meaning |
|---|---|
| 200, `outcome` `settled` | The row is `RELEASED`. On L2, `allocations` says whether the row's VLAN number is `released`, and lists every other number of the reservation that no wiring row named, which the call releases too. A number another row still names is not released: settle that row too. `defined_on` lists the switches where HERD may have left the VLAN defined (gone, not answering, or where the VLAN was there before HERD). The number can have been assigned again since: before you remove the VLAN from a switch by hand, check that no `ACTIVE` allocation holds the number there, as below. |
| 200, `allocation_check` `failed` | The row is settled, and its VLAN number may still be held. Send the same call again. |
| 200, `outcome` `already_settled` | The row was settled by this call before. Nothing was written, and the VLAN check ran again. |
| 409, another pass is driving the row | Wait for it, and read the row again. |
| 409, the row changed | Read the row again, and check the switch again. |
| 409, the reservation's wiring is not frozen | The reservation has not ended, or its end was never handled ("Inspecting the NATS DLQ" below). |

The call deletes the VLAN on each switch where HERD created it, inside the request, so it can
take minutes when a switch does not answer. If the connection drops, the row may be settled
all the same: read the wiring status, and send the same call again, as often as needed. A
VLAN delete that was cut off is not tried again; the answer lists its switch in `defined_on`.

To check a switch of `defined_on`, list the `ACTIVE` allocations with the number. When one
names the switch in either list, the VLAN is in use there: leave it.

```sql
SELECT reservation_id, switch_device_ids, defined_switch_ids
FROM execution.vlan_assignments WHERE vlan_id = <number> AND status = 'ACTIVE';
```

A settled row no longer counts as holding its ports, so a connection on them can be made
shared again.

### Devices left RESERVED with no reservation

A housekeeping step after the upgrade to the release that carries reservations revision 0028.
From that release on, a release inventory does not take is stored and repeated
(RES-HOLD-12), so an outage as a rule leaves no such device behind; section 13 of
`docs/specs/reservations.md` has the ways it still can. One that an earlier release left
`RESERVED`, because inventory did not answer when its reservation ended, is not known to the
new one and stays as it is until it is set by hand. This query only reads. Run it against the
stack's database, as a role that reads both schemas (for example
`docker compose exec postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"`). It lists each
exclusive device that shows `RESERVED`, that no reservation in `PENDING_PROVISION` or
`ACTIVE` has, and whose release is not owed, with the end of the last reservation that had
it (empty when there was none, or when an edit took the device off).

```sql
SELECT d.id, d.name, (SELECT max(coalesce(r.ended_at, r.end_time)) FROM reservations.reservation_devices m
                      JOIN reservations.reservations r ON r.id = m.reservation_id
                      WHERE m.device_id = d.id AND r.status IN ('COMPLETED', 'CANCELLED', 'FAILED')) AS last_ended_at
FROM inventory.devices d JOIN inventory.device_templates t ON t.id = d.template_id
WHERE d.status = 'RESERVED' AND t.exclusive
  AND NOT EXISTS (SELECT 1 FROM reservations.reservation_devices m
                  JOIN reservations.reservations r ON r.id = m.reservation_id
                  WHERE m.device_id = d.id AND r.status IN ('PENDING_PROVISION', 'ACTIVE'))
  AND NOT EXISTS (SELECT 1 FROM reservations.owed_releases o WHERE o.device_id = d.id)
ORDER BY d.name;
```

The query cannot tell such a device from one an admin set `RESERVED` by hand to keep it out
of use, nor from an instance device that execution is about to delete, so look at each before
you change it. To free one, set its status to `AVAILABLE` on its page in the web app. Do it
when no booking of the device is about to start: a status set by hand is not held back by a
reservation. The same query finds a device that a restore of one schema left `RESERVED`, and
one whose release was given up (`owed_release_given_up` in the reservations log, which names
the device when a reservation has a name stored for it) when it still shows `RESERVED` and no
reservation has it.

To take a device out of use while a reservation has it, set it `MAINTENANCE` or `OFFLINE`: no
release changes that, neither the end of the reservation nor the sweep, so set it `AVAILABLE`
yourself when the device can be booked again. A scheduled reservation that starts on
the device meanwhile leaves the status as it is too, but it does start, and is `ACTIVE` with a
device out of use (`hold_leaves_admin_status` in the reservations log), so cancel or move the
bookings that are due. When you set the device `AVAILABLE` while a reservation has it, it reads
`RESERVED` within a tick.

### Wires of devices a reservation no longer holds

A housekeeping step after the upgrade to the release that carries reservations revision 0027,
once both reservations and cabling run it. Run the queries against the stack's database (for
example `docker compose exec postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"`), as a role
that reads both schemas. Do not run the second one on v0.9.2 or earlier.

The first only reads. It lists, for each active reservation, every device that its last saved
live-edit canvas draws and that the reservation does not hold: the version and the time of
that save, and how many wires (`wires`) and Layer 3 routes (`routes`) the device has there. It
leaves out a device whose release is already owed, transit switches, which are no part of the
canvas, and a canvas that holds no list of nodes. A row with no wires and no routes has
nothing to release: the device was only drawn. When there is no other row, there is nothing
to do.

```sql
WITH latest AS (
  SELECT DISTINCT ON (v.fork_id) v.fork_id, v.version_number, v.created_at, v.canvas_data::jsonb AS canvas
  FROM cabling.fork_versions v ORDER BY v.fork_id, v.version_number DESC
), drawn AS (
  SELECT f.reservation_id, l.fork_id, l.version_number, l.created_at,
         lower(n->'data'->'device'->>'id') AS device_id
  FROM latest l
  JOIN cabling.reservation_fork f ON f.id = l.fork_id AND f.status = 'ACTIVE'
  CROSS JOIN LATERAL jsonb_array_elements(
    CASE WHEN jsonb_typeof(l.canvas->'nodes') = 'array' THEN l.canvas->'nodes' ELSE '[]'::jsonb END) n
  WHERE n->'data'->'device'->>'id' ~* '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
)
SELECT DISTINCT d.reservation_id, d.device_id, d.version_number AS saved_in_version, d.created_at AS saved_at,
       (SELECT count(*) FROM cabling.fork_connections c WHERE c.fork_id = d.fork_id
          AND d.device_id::uuid IN (c.device_a_id, c.device_b_id)) AS wires,
       (SELECT count(*) FROM cabling.fork_l3_routes l3 WHERE l3.fork_id = d.fork_id
          AND l3.device_id = d.device_id::uuid) AS routes
FROM drawn d
JOIN reservations.reservations r ON r.id = d.reservation_id AND r.status = 'ACTIVE'
WHERE NOT EXISTS (SELECT 1 FROM reservations.reservation_devices m
                  WHERE m.reservation_id = d.reservation_id AND m.device_id = d.device_id::uuid)
  AND NOT coalesce(r.pending_fork_prune_device_ids::jsonb ? d.device_id, false)
ORDER BY 1, 2;
```

The second writes the same devices into the owed releases of their reservations and answers
each reservation it wrote with everything it owes now. It waits for an edit of such a
reservation that is under way, and adds to what that edit left owed. It releases nothing
itself: the expiration sweep releases the wires within the next ticks (RES-FORK-17), saves a
version of the canvas without the devices, and tells execution, which takes the wires off the
switches.

```sql
WITH latest AS (
  SELECT DISTINCT ON (v.fork_id) v.fork_id, v.canvas_data::jsonb AS canvas
  FROM cabling.fork_versions v ORDER BY v.fork_id, v.version_number DESC
), gone AS (
  SELECT DISTINCT f.reservation_id, lower(n->'data'->'device'->>'id') AS device_id
  FROM latest l
  JOIN cabling.reservation_fork f ON f.id = l.fork_id AND f.status = 'ACTIVE'
  CROSS JOIN LATERAL jsonb_array_elements(
    CASE WHEN jsonb_typeof(l.canvas->'nodes') = 'array' THEN l.canvas->'nodes' ELSE '[]'::jsonb END) n
  WHERE n->'data'->'device'->>'id' ~* '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
    AND NOT EXISTS (SELECT 1 FROM reservations.reservation_devices m WHERE m.reservation_id = f.reservation_id
                    AND m.device_id = (n->'data'->'device'->>'id')::uuid)
), owed AS (
  SELECT r.id, (SELECT json_agg(DISTINCT x ORDER BY x) FROM (
      SELECT device_id AS x FROM gone s WHERE s.reservation_id = r.id
      UNION SELECT jsonb_array_elements_text(CASE WHEN jsonb_typeof(r.pending_fork_prune_device_ids::jsonb) = 'array'
                   THEN r.pending_fork_prune_device_ids::jsonb ELSE '[]'::jsonb END)) u) AS ids
  FROM reservations.reservations r
  WHERE r.status = 'ACTIVE' AND EXISTS (SELECT 1 FROM gone s WHERE s.reservation_id = r.id)
  FOR UPDATE OF r
)
UPDATE reservations.reservations r SET pending_fork_prune_device_ids = owed.ids
FROM owed WHERE owed.id = r.id AND r.status = 'ACTIVE'
RETURNING r.id, r.pending_fork_prune_device_ids;
```

The third shows what is still owed. The sweep takes a batch of reservations on each tick, so
the more of them the second query answered, the more ticks it takes until this one answers
nothing.

```sql
SELECT r.id, r.pending_fork_prune_device_ids FROM reservations.reservations r
WHERE r.status = 'ACTIVE' AND r.pending_fork_prune_device_ids IS NOT NULL ORDER BY r.id;
```

From then on the first query lists only devices with no wires and no routes, and the released
wires show in each reservation's Wiring tab. A release that stays owed is one that fails, which
the reservations log names as `reservation_fork_prune_failed`, or one of a reservation that has
a topology and no fork yet. That one is no failure and is not logged: it goes on the next ticks
after the fork is made, for which opening the reservation's live edit once is enough unless
cabling refuses the fork, or when the reservation ends.

## Remote access to NATS and Postgres

`docker-compose.yml` publishes NATS (`HERD_NATS_PORT` and `HERD_NATS_MONITOR_PORT`, default 4222 and 8222) and Postgres (`POSTGRES_PORT`, default 5433) on loopback only, matching the Traefik dashboard's loopback bind (issue #708): NATS carries no broker authentication at all, and a wide bind on either would be reachable from the LAN or the open internet on a host with no firewall in front of it. The recipes below reach NATS from a one-off `natsio/nats-box` container on the stack's Docker network, which needs no host port at all. From a remote host, either run the same commands over SSH, or forward the port first (`ssh -L 4222:localhost:4222 <host>` or `-L 5433:localhost:5433`) and point a local client (the `nats` CLI, `psql`) at `localhost`. Never widen the compose binding to reach either service remotely.

## Inspecting the NATS DLQ

The durable consumers below feed off these source streams (`HERD_RESERVATIONS` for `herd.reservations.*`, `HERD_HEALTH` for `herd.health.*`, `HERD_EXECUTION` for `herd.execution.*`, `HERD_INVENTORY` for `herd.inventory.*`). Each consumer routes its failures to its own 4-token DLQ subject so one consumer's failures do not mask another's. All DLQ subjects are captured by a single dedicated `HERD_DLQ` stream (`herd.*.dlq.>` subjects), created by the execution service at startup. The DLQ subjects are deliberately one token longer than any consumer's 3-token filter, so a DLQ'd message is never redelivered to the consumer that failed it:

- `execution` consumer (`execution-consumer`), DLQ `herd.reservations.dlq.execution`
- `notifications` consumer (`notifications-consumer`), DLQ `herd.reservations.dlq.notifications`
- `notifications` health consumer (`notifications-health-consumer`), DLQ `herd.health.dlq.notifications`
- `integration` webhooks consumer (`integration-webhooks-consumer`), DLQ `herd.reservations.dlq.integration`
- `integration` webhooks health consumer (`integration-webhooks-health-consumer`, issue #831), DLQ `herd.health.dlq.integration`
- `reservations` activity consumer (`reservations-execution-activity`, issue #1944), DLQ `herd.execution.dlq.reservations`
- `reservations` inventory activity consumer (`reservations-inventory-activity`, issue #1945), DLQ `herd.inventory.dlq.reservations`

Messages that poisoned any consumer (bad JSON, JSON that is not an object, or exhausted `max_deliver=5`) land on the consumer's DLQ subject, as does an execution event whose failure no retry can change, on its first delivery (log action `nats_dlq_permanent`; for example a dynamic recipe whose template, hypervisor, or secret is missing, or whose package fails the load's checks), and a `device.activity` event the contract refuses, on its first delivery too. They are retained in `HERD_DLQ` within the stream's `max_age` (see JetStream durability below); on the dev/test path they are retained only until the next container recreate.

The compose `nats` service runs `nats:2.10.29-alpine` (pinned with its digest), which ships only `nats-server`: there is no `nats` CLI inside it, so running `nats` in that container fails with "executable file not found". Run the CLI from a one-off `natsio/nats-box` container on the stack's network instead, the same form `docs/TROUBLESHOOTING.md` uses. The network is `<compose project>_herd-net` (for example `herd-public_herd-net` for a checkout in `herd-public/`; `docker network ls | grep herd-net` lists it). Every command below goes through this one shell variable; `nats-box:0.14.5` carries natscli 0.1.5, whose flags these commands use:

```bash
NATS="docker run -i --rm --network herd-public_herd-net natsio/nats-box:0.14.5 nats --server nats://nats:4222"
```

```bash
# The DLQ stream: message count, first and last sequence
$NATS stream info HERD_DLQ

# How many messages each DLQ subject holds
$NATS stream subjects HERD_DLQ

# The newest message on one DLQ subject
$NATS stream get HERD_DLQ --last-for 'herd.reservations.dlq.execution'      # execution
$NATS stream get HERD_DLQ --last-for 'herd.reservations.dlq.notifications'  # notifications (reservations)
$NATS stream get HERD_DLQ --last-for 'herd.health.dlq.notifications'        # notifications (health)
$NATS stream get HERD_DLQ --last-for 'herd.reservations.dlq.integration'    # integration webhooks (reservations)
$NATS stream get HERD_DLQ --last-for 'herd.health.dlq.integration'          # integration webhooks (health)
$NATS stream get HERD_DLQ --last-for 'herd.execution.dlq.reservations'      # reservations activity (execution)
$NATS stream get HERD_DLQ --last-for 'herd.inventory.dlq.reservations'      # reservations activity (inventory)

# Walk the stream one message at a time by sequence (the range is in stream info)
$NATS stream get HERD_DLQ 1
```

These are read-only: `stream get` fetches by sequence or subject and creates no consumer, so inspecting leaves no state on the server.

Each DLQ message is a verbatim copy of the original event payload. Reservation events look like `{"event": "reservation.created", "reservation_id": "...", ...}`; health events look like `{"event": "device.health_transition", "device_id": "...", "transition_kind": "bad_news", ...}`.

### Replaying a DLQ message

Once you understand what made the message fail and have fixed the underlying cause, re-publish it on the original subject. Every durable consumer bound to that subject receives it: for `herd.reservations.*` that is execution, notifications, and integration's webhooks consumer; for `herd.health.*` it is notifications and integration's webhooks health consumer (execution publishes health events, it does not consume them); for `herd.execution.*` it is reservations' activity consumer and for `herd.inventory.*` its inventory activity consumer, and a replayed `device.activity` changes nothing the first delivery wrote (the ledger keeps one row per reservation, device, and hour).

Know what a replay can and cannot do before sending one:

- Broker dedup: JetStream drops a message whose `Nats-Msg-Id` it saw inside the stream's duplicate window, so the command below stamps a fresh id with natscli's `{{ID}}` template. A replay without the header is not deduplicated by the broker at all.
- Consumer dedup: consumers key idempotency on the payload `event_id`, which the replay keeps. A consumer that already handled the event does not act on it twice (notifications are unique per recipient and event, and integration skips a webhook target its ledger marked `delivered`, though it tries again for one marked `dead` or `failed`). The consumer that dead-lettered the event never recorded it, so it is the one the replay is for.
- Event corroboration: execution checks every reservation lifecycle event against the reservation's current status before acting (`created` needs `PENDING_PROVISION` or `ACTIVE`, `updated` needs any status that is not terminal, `provision_requested` needs `PENDING_PROVISION`, `wiring_changed` needs `ACTIVE`, `cancelled`, `completed`, and `failed` need a terminal status). A replay whose reservation has moved on is acknowledged and dropped with the log action `nats_event_unverified`, so replaying an old `reservation.created` for a reservation that has since ended does nothing in execution. Replays are meaningful while the reservation still holds the status the event describes, and for terminal events whose teardown failed (see the dynamic-instance teardown section of `docs/TROUBLESHOOTING.md`).

- A dead-lettered `reservation.wiring_changed` needs no replay (issue #2107) as long as at least one execution replica runs the wiring retry channel (`WIRING_RETRY_ENABLED=true`, the default); with it off on every replica no sweep runs, and the version waits for a replay or the reservation's next save. Execution's wiring lag sweep, which runs after every wiring retry tick, compares each live reservation's last applied fork version with cabling's newest one and, once that version has been stored longer than the consumer's redelivery window (231 seconds at the defaults) and cabling, reservations, and inventory answer again, runs the same full reconcile a save would. It logs `wiring_lag_reconciled` with the reservation id when it has applied one, and `wiring_lag_reconcile_failed` (class name only) when a reservation's reconcile fails for a reason other than an upstream outage; that reservation is then tried again after a doubling wait of up to one hour, and its dead letter stays in `HERD_DLQ` for you to read. A replay of such an event is still harmless: once the sweep or a later save applied the reservation's newest version, the replayed version is at or below it and is a no-op. No two wiring passes of one reservation run at once on any replica while each holds its lock: each holds a per-reservation Postgres advisory lock on a connection of its own, opened outside execution's pool and idle outside any transaction, for as long as the pass runs, so a pass takes no pooled connection for its lock and any accepted pool size runs it; each running pass costs one Postgres connection beyond the pool, at most two per execution replica (the consumer's pass and the sweep's). A consumer that finds the lock taken waits for it, and since it takes one message at a time it holds up every reservation event on its replica (provisioning and teardown included) meanwhile; its message keeps heartbeating, so the wait causes no redelivery and no dead letter. If a lock connection is lost mid-pass (a Postgres restart or failover, a network drop, `pg_terminate_backend`, or `idle_session_timeout`), Postgres releases the lock, and another pass of that reservation can start. The first pass checks that it still holds its lock before each wiring layer (L1, L2, L3) and right before it records the applied version; at the first check after the loss it stops, logs `wiring_pass_lock_lost` with the reservation id and the step, and its message is redelivered, or on its last delivery dead-lettered and then healed by the lag sweep (a pass the sweep runs itself is counted failed and tried again later). Each check's read has a bound of its own: a read with no answer within 5 seconds is cut off, its connection is closed (SQLAlchemy forces the close after at most 2 more seconds), and the check counts the lock as lost, as it does a read that raises, so a pass whose database stops answering stops instead of waiting on the network. What the first pass had already started in the layer it was in finishes, so for that short span two passes can still overlap. Do not set `idle_session_timeout` for the role execution connects with: Postgres closes a lock connection left idle longer than that, and its pass then stops at its next check. After a restore of execution's database, reservations whose recorded version is missing or behind cabling's get the same full reconcile, at most five a tick.

Save the payload from `stream get` (the JSON body only) to `msg.json`, then publish it on the ORIGINAL subject, not the DLQ subject:

```bash
$NATS pub -H 'Nats-Msg-Id:{{ID}}' 'herd.reservations.created' --force-stdin < msg.json
```

### Discarding DLQ messages

If the events are stale (e.g. you've already manually fixed the state), purge the relevant DLQ subject. `--force` skips the confirmation prompt, which cannot be answered through `docker run` without a terminal:

```bash
$NATS stream purge HERD_DLQ --force --subject 'herd.reservations.dlq.execution'
$NATS stream purge HERD_DLQ --force --subject 'herd.reservations.dlq.notifications'
$NATS stream purge HERD_DLQ --force --subject 'herd.health.dlq.notifications'
$NATS stream purge HERD_DLQ --force --subject 'herd.reservations.dlq.integration'
$NATS stream purge HERD_DLQ --force --subject 'herd.health.dlq.integration'
$NATS stream purge HERD_DLQ --force --subject 'herd.execution.dlq.reservations'
$NATS stream purge HERD_DLQ --force --subject 'herd.inventory.dlq.reservations'
```

### JetStream durability

Under `make up` and the gate stack, JetStream state (streams, unconsumed events, DLQ contents, consumer positions) is ephemeral by design: it lives in a directory the dev compose override points at instead of a mounted volume, so it is lost on a container recreate (image bump, `up -d --build`, `--force-recreate`, `gate-down`). A plain `docker restart` keeps it, since the container filesystem is untouched; only a recreate wipes it. This is deliberate, for clean-start test isolation: a volume there would let stale events from a previous run outlive a wiped Postgres, and a consumer pulling one would NAK it into the DLQ as unresolvable state.

Under `make prod`, JetStream state persists in the `nats-data` named volume, mounted at `/data`; a recreate (`docker compose -f docker-compose.yml up -d --force-recreate nats`, an image bump, a host reboot) keeps stream contents. The volume is purged only by `make clean-data`, not by a normal `make down`.

The transactional-outbox relay (`herd_common.outbox`) marks an event published once JetStream acks the publish, and does not replay it. So on the ephemeral dev/test path, an event a lagging or down consumer had not yet pulled before a recreate is gone; the expiration-sweep backstops (dynamic-provisioning timeout, physical-only stranded-`PENDING_PROVISION` revert) cover some of the resulting gaps, not all. This is the accepted tradeoff for the ephemeral path; `make prod`'s durable store does not have this gap.

Each stream's retention is capped by `max_age`, applied through `herd_common.jetstream.ensure_stream` (an add-or-update helper: plain `add_stream` against a stream that already exists with a different configuration errors instead of returning it, which would break boot on an upgraded-in-place stack). The cap is configurable via `NATS_STREAM_MAX_AGE_SECONDS` (see `docs/ENV_VARS.md`), read by the reservations service (`HERD_RESERVATIONS`), the inventory service (`HERD_INVENTORY`), and the execution service (`HERD_HEALTH`, `HERD_EXECUTION`, `HERD_DLQ`); 0 disables the cap. Without a cap, a durable `make prod` volume would grow unbounded.

Durable CONSUMERS get the same add-or-update treatment, for the same reason (issue #895): `herd_common.jetstream.ensure_consumer` calls `add_consumer` for every durable at boot, which updates an already-existing durable's config in place (a compatible field change, such as this issue's `ConsumerConfig.backoff` removal, updates cleanly; proven live against nats-server 2.10.29). This matters only where a durable's config can outlive a code change: under `make up` and the gate stack every durable is recreated empty along with its ephemeral stream, but under `make prod`'s persistent `nats-data` volume a durable created by an older image keeps its old config across a plain image upgrade unless something explicitly re-applies it. Before `ensure_consumer` existed, `js.pull_subscribe`'s own create-or-bind logic only created a MISSING durable and otherwise bound to whatever config the server already had, so an upgrade would have silently kept the stale config forever; no manual `nats consumer rm` step is needed for this fix to take effect on an upgrade.

## TLS certificate rotation

Certs live in `infra/traefik/certs/`. `infra/traefik/dynamic.yml` loads exactly two files there, `server-chain.crt` (the certificate, followed by any intermediates) and `server.key`, both as the certificate for clients that send SNI and as the default store's `defaultCertificate`, which is what a client that sends no SNI gets; every client that connects by IP address is one. Neither file is tracked (issue #1239), and the repository no longer ships the old root, intermediate, and leaf certificates. Because the pair is also the default certificate, a pair Traefik cannot load (missing, empty, or a key that does not match) leaves it with no default store, and it then answers no TLS handshake at all rather than falling back to its built-in certificate (log line `Error while creating certificate store ... tlsStoreName=default`; see [TROUBLESHOOTING.md](TROUBLESHOOTING.md)).

```
infra/traefik/certs/
  README.md            # tracked, so the directory exists in every clone
  server-chain.crt     # loaded by Traefik (certFile); written by make certs, or yours
  server.key           # loaded by Traefik (keyFile); written by make certs, or yours
```

`make certs` (which `make up`, `make dev`, `make prod`, and the gates' stack start run first, and which the CI integration job and nightly run as a step before their `make _ci-stack-up`, a `docker compose up -d`) generates them when `server.key` is absent: an RSA 2048 key and a self-signed certificate valid for ten years, subject `CN=HERD dev gateway`, with the subject alternative names `DNS:localhost`, `IP:127.0.0.1`, `IP:<HERD_GATEWAY_BIND>` when that is set to an address other than `0.0.0.0` (read from the environment or `.env`, as the gateway URL is), and every entry of `CERT_SANS` (comma-separated `DNS:<name>` and `IP:<address>` entries; anything else is refused and nothing is written). It never writes over an existing key: with both files present it prints one line and runs no openssl; with the key present and `server-chain.crt` missing it issues a new self-signed certificate for the existing key. Trusting the certificate on clients is a manual step (FRESH_SETUP.md step 3 has the Ubuntu, Windows, and macOS commands); nothing in the Makefile installs it.

To rotate the generated certificate (a new name or address, or a suspected key leak):

1. `make certs CERT_FORCE=1`, with `CERT_SANS=...` if clients use names or addresses beyond localhost and the bind address. It regenerates the key and the certificate and says so.
2. Recreate Traefik so it loads them: `docker compose up -d --no-deps --force-recreate traefik` (add `-p <project>` for the gate stack). Traefik watches `dynamic.yml`, not the certificate files, so a running gateway keeps the old certificate until then. Recreate rather than restart a Traefik created before #1240 (see the restart rule in [DEVELOPMENT.md](specs/DEVELOPMENT.md#gateway-ports-guard-and-traefik)).
3. Trust the new certificate on every client again.

To use a certificate of your own (a CA-signed one, or a validity macOS accepts, at most 825 days), write its full chain to `server-chain.crt` and its key to `server.key`, then recreate Traefik as above. `make certs` leaves an existing pair alone, so it never replaces yours; do not pass `CERT_FORCE=1` afterwards. The SAN list must name every host name and IP address users browse to (for example `IP:192.0.2.10` or `DNS:lab.example.com`).

## Browser security headers

Since issue #1332 the gateway adds browser security headers to every answer a router serves on HTTPS (OPS-GUARD-15 in `docs/specs/operations-and-observability.md`). An answer Traefik makes itself, with no router, such as its own 404 for a path no working router matches, carries none of them. Both middlewares are defined in `infra/traefik/dynamic.yml`:

| Header | Value | Sent on |
|---|---|---|
| `X-Content-Type-Options` | `nosniff` | every router (the `security-headers` middleware, attached to the `websecure` entry point by the Traefik command in `docker-compose.yml`) |
| `X-Frame-Options` | `DENY` | every router |
| `Referrer-Policy` | `same-origin` | every router |
| `Content-Security-Policy` | the policy below, enforced | the frontend router only (the `frontend-csp` middleware, named by the frontend's router label) |

There is no `Strict-Transport-Security` header, by decision: the generated certificate is self-signed (issue #1239), and a browser that has seen HSTS refuses to let its user click past a certificate warning. The API routers (`/api/<service>` and `/api/v1`) carry no Content-Security-Policy, by decision: each service's live Swagger page (`/api/<service>/docs`, see "Healthchecks and monitoring") loads its script from a CDN and starts it with an inline script, which the policy would block. `X-Frame-Options: DENY` still applies there, so no page of HERD can be framed. The web app keeps its access and refresh tokens in `localStorage` (ADR 0016 keeps that; an `HttpOnly` cookie is listed under Later in `PLANNED_FEATURES.md`); the policy is what stands between a future injection bug and those tokens.

The policy, directive by directive, with what in the built web app needs each source (read from `frontend/index.html`, `frontend/vite.config.ts`, `frontend/src/`, and a production `vite build`):

- `default-src 'self'`: the fallback for every kind of load not named below. The app loads no font (the body uses the system font stack in `frontend/src/index.css`, and the built CSS holds no `@font-face` or `url(`), no media, no manifest, and starts no worker.
- `script-src 'self'`: the built `index.html` names one module script (`/assets/index-<hash>.js`) and `modulepreload` links, and every page chunk loads through `import()` from `/assets/`. The build has no inline script and no `eval` or `new Function`. The React Query devtools that `frontend/src/main.tsx` mounts compile to nothing in a production build.
- `style-src 'self' 'unsafe-inline'`: the stylesheets are `/assets/*.css` (Tailwind is compiled at build time; React Flow's stylesheet arrives as a link with the editor's chunks). `'unsafe-inline'` is needed because react-hot-toast (through goober) creates a `<style id="_goober">` element at run time and writes its rules into it, with no nonce; it also admits `style` attributes in markup (React itself sets styles through the DOM, which no policy restricts).
- `img-src 'self' data:`: `/herd.svg` (the tab icon and the logo on the sign-in pages, linked as `/herd.svg?v=2`; the `<style>` inside the file is admitted by `'unsafe-inline'` above), and the template icons, which the template editor stores as `data:` URLs (`FileReader.readAsDataURL`) and the inventory, device, template, and topology pages show in `<img>`. An icon set through the API to an address on another site, or to a `blob:` URL, is not shown. The `lucide-react` icons are inline SVG elements and load nothing.
- `connect-src 'self'`: every API call is same-origin: axios with base URL `/api` (and `/api/config` on the config page), and `fetch` for the assistant's answer stream (`/api/ai/reservations/<id>/assistant/stream`, read from the response body, not `EventSource`). The app opens no WebSocket.
- `object-src 'none'`: the app embeds no `<object>` or `<embed>`.
- `base-uri 'self'`: the app has no `<base>` element.
- `frame-ancestors 'none'`: no site may frame the app, the same rule as `X-Frame-Options: DENY` for browsers that read only the policy.

`form-action` is not set: the app submits no form natively (its forms are handled in script), and single sign-on is a top-level navigation (`window.location.assign` to `/api/auth/oidc/login`), which the policy does not restrict; neither are the links to the published manual and to LinkedIn, and the file downloads (a `blob:` URL on a link with `download`).

What to do when a page breaks under the policy: the browser refuses the load and fires a `securitypolicyviolation` event naming the directive and the refused address. Chromium also logs a console error for most refusals, but not for a refused `eval`, so the browser's console is not a complete record. The per-PR smoke pass (`make test-smoke`) records those events on every page it loads and fails the page with a `CSP violation: <directive> <blocked URI>` line for each (for example `CSP violation: img-src https://cdn.example/x.png`); it also fails the page on a console error that names a Content Security Policy refusal no event reported (a page refused as a frame fires no event in the page that frames it), and it fails a page served without exactly this policy. A new source the app genuinely needs is added to the policy in `infra/traefik/dynamic.yml` and to the expected value in `tests/unit/test_gateway_security_headers.py` in the same change, with its reason here. `dynamic.yml` reaches Traefik as a single-file bind mount, so an edit that replaces the file (a git checkout or pull, or an editor that saves by writing a new file and renaming it over the old one) leaves the running gateway on the old file: after changing the policy, recreate Traefik (`docker compose up -d --no-deps --force-recreate traefik`, with `-p <project>` for the gate stack), as for a new certificate above. A change to the Traefik command (the entry point line) needs `make up`, which recreates Traefik when its command changed.

## Gateway request timeout

The gateway's HTTPS entry point reads a whole request, body included, for at most 300 seconds (issue #2040, OPS-GUARD-20 in `docs/specs/operations-and-observability.md`): the Traefik command in `docker-compose.yml` sets `--entryPoints.websecure.transport.respondingTimeouts.readTimeout=300s`. Traefik v3's own default is 60 seconds, which cut a request whose body took longer than that to arrive (a `504` or a `499` in our measurements). The value bounds how long a request takes to ARRIVE; it does not bound how long a service takes to answer, and answers of 130 and 320 seconds were measured and not cut. It is sized from body size: the largest body a route takes at its defaults is AI generate's, 26,476,544 bytes (5 files of 5 MiB plus 256 KiB), which needs a link of 706 kbit/s or faster to arrive in 300 seconds. It is finite so that a slow client cannot hold a request read open for ever. `writeTimeout` (0, no bound) and `idleTimeout` (180 seconds) are left at Traefik's defaults. A running Traefik takes the flag only when it is recreated (`docker compose up -d --no-deps --force-recreate traefik`), not restarted; see `docs/TROUBLESHOOTING.md`, "A large or slow upload fails after 60 seconds".

## Secrets-service key rotation

Two independent rotations; know which one you need (see `docs/ARCHITECTURE.md`
for the envelope-encryption model):

**KEK rotation** (the environment key leaked or is due for rotation). Cheap:
it re-wraps stored data-encryption keys and never touches secret rows.

1. Generate a new key: `python3 -c "import os,base64; print(base64.b64encode(os.urandom(32)).decode())"`.
2. In `.env`, move the current `SECRETS_KEK` value to `SECRETS_KEK_PREVIOUS`
   and set `SECRETS_KEK` to the new key.
3. `docker compose up -d secrets` (recreate so the new env applies; a plain
   restart does not re-read `.env`). Boot re-wraps every stored key under the
   new KEK and logs `keyring_rewrapped`.
4. Remove `SECRETS_KEK_PREVIOUS` from `.env`. Done; the old KEK is dead.

**DEK rotation** (rotate the key that actually encrypts values). O(number of
secrets), all in one transaction:

```
POST /api/secrets/keys/rotate      (admin JWT)
```

introduces a new key version, re-encrypts every secret to it, and retires (but
retains) prior versions so nothing becomes undecryptable. Verify with a reveal
afterwards. With several secrets replicas, the others need no restart: each
reads a key version it has not seen from the key table on first use, and every
write encrypts under the newest unretired version in the table. Rotations are
serialized by a Postgres advisory lock, so a second rotation waits and then
moves to the next version; if one is refused anyway it answers 409 and changed
nothing, so retry it. A 503 `Secret key material is unavailable to this service`
means a replica cannot unwrap a stored key version (a missing row or a
different `SECRETS_KEK` from the other replicas); the log names the version
under action `key_version_unavailable`.

Losing `SECRETS_KEK` with no `SECRETS_KEK_PREVIOUS` window makes stored
secrets unrecoverable; there is no backdoor. Keep the KEK in whatever secret
management wraps your `.env`, and note that database backups (below) are
useless for secret recovery without the KEK from the same era, which is a
feature.

## Single sign-on recovery

Applies when `AUTH_METHOD=oidc` (ADR 0016). Every single sign-on account is linked to exactly one identity, the pair of
the ID token's `iss` (the issuer) and `sub` (the provider's id for the person), compared
as exact strings. HERD never links a sign-in to an account by email: a sign-in whose
pair is unknown is a first sign-in, and it is refused when its email or username
belongs to any account. Three superadmin routes repair the link, API only (issue
#1399): `POST /api/auth/admin/federated-identities/rewrite-issuer`,
`PUT /api/auth/users/{user_id}/federated-identity`, and
`GET /api/auth/users/{user_id}/federated-identity/candidates`. None changes an account
id, so groups, grants, reservations, and tokens are kept. The rules are IAM-OIDC-29 to
IAM-OIDC-39 in [identity-and-access.md](specs/identity-and-access.md).

The commands below run from any machine that reaches the gateway. Set `GW` to the
address users browse to (for example `GW=https://herd.example.com`); add curl's
`--cacert <file>` when the client does not trust the gateway's certificate. They
use `jq`. Change an `OIDC_*` setting where the deployment keeps it: on the config page
(Save and Restart) once a save there has made `config.json` outrank the environment,
otherwise in `.env`, then recreate auth with `docker compose up -d auth` (a restart
does not re-read `.env`).

### Getting a superadmin session in OIDC mode

The routes answer only a superadmin, in any `AUTH_METHOD`. In OIDC mode the superadmin
is the local account seeded from `SUPERADMIN_EMAIL`, and password sign-in is refused
unless `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN=true`. Use whichever of these you have:

- Break-glass on: `TOKEN=$(curl -sS -X POST "$GW/api/auth/login" -H 'Content-Type: application/json' -d '{"email": "<superadmin email>", "password": "<superadmin password>"}' | jq -r .access_token)`
- A superadmin API token minted earlier (`POST /api/auth/tokens` with `"role": "superadmin"`): `TOKEN=$(curl -sS -X POST "$GW/api/auth/tokens/exchange" -H 'Content-Type: application/json' -d '{"token": "<api token>"}' | jq -r .access_token)`
- A superadmin session that is still signed in (its refresh token works in every mode).

With none of them, set `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN=true` where the deployment
keeps its OIDC settings: on the config page (OIDC group, Save and Restart) once a save
there has made `config.json` outrank the environment, which is the case when the page
switched the stack to OIDC mode, since the page saves every field it shows; otherwise in
`.env`, then recreate auth. The config page has its own password, so it works while no
one can sign in to HERD. Then use the first line. Set it back to `false` the same way
when you are done; auth logs a WARNING at startup and at every such sign-in while it is
on. An
access token lasts `AUTH_ACCESS_TOKEN_EXPIRE_MINUTES` (default 30); fetch a new one the
same way when it expires.

### Changing the OIDC issuer

Use this when `OIDC_ISSUER` must change while the provider keeps every person's `sub`:
a renamed provider URL, a tenant URL change, a trailing slash added or dropped to match
a new discovery document, or a provider migration that preserves user ids. If the new
provider issues different `sub` values, do NOT use the rewrite: it would give each
account to whoever holds the same `sub` string at the new provider; relink people one
at a time instead (next section).

1. Get a superadmin session (above) and keep it for the whole change.
2. Dry run, from the issuer accounts were linked under (the current `OIDC_ISSUER`,
   exactly, trailing slash included) to the new one:

   ```bash
   curl -sS -X POST "$GW/api/auth/admin/federated-identities/rewrite-issuer" \
     -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"old_issuer": "https://idp.example.com/realms/herd", "new_issuer": "https://idp.example.com/realms/herd/", "dry_run": true}'
   ```

   The answer is `{"dry_run": true, "matched": N, "conflicts": C, "rewritten": 0,
   "collisions": [...], "collisions_truncated": false}`. `matched` should be the number
   of single sign-on accounts; 0 means `old_issuer` is not the stored string.
   `conflicts` must be 0 (see "If the rewrite refuses" below when it is not).
3. Run it: the same command with `"dry_run": false`. It answers `"rewritten": N`, or
   409 with `detail` `Rewrite refused: ...; nothing was changed` and the same
   `conflicts` and `collisions` fields.
4. Change `OIDC_ISSUER` in `.env` to the new value and recreate auth:
   `docker compose up -d auth`.
5. Run the dry run of step 2 again, old issuer to new. If `matched` is above 0, run
   step 3 again: those are people who signed in for the first time between steps 3 and
   4 (below).
6. Verify: one person signs in with single sign-on and lands in their own account.

Between steps 3 and 4, while the provider still issues the old issuer, a returning
person finds no identity and is refused as a collision, but a person signing in for the
FIRST time is given a new account under the old issuer, which would lock them out after
the change; step 5 moves those. While `OIDC_ISSUER` names an issuer the provider's
discovery document does not, every sign-in answers "Single sign-on is unavailable" and
nothing is created at all. Keep the window short and tell users. Do not swap steps 3
and 4: with the new issuer configured and the rewrite not yet run, a returning person
whose provider email changed since their account was created is given a second account
under the new issuer, whose identity then makes the rewrite refuse.

If the rewrite refuses (or a dry run shows `conflicts`): each entry of `collisions`
names the two accounts of one person, `old_issuer_account_id` (the account linked under
the old issuer, which holds the person's groups, grants, and reservations) and
`new_issuer_account_id` (a second account created under the new issuer). Keep the first.
For each pair, retire the second account's identity, deactivate it, then run step 3
again:

```bash
curl -sS -X PUT "$GW/api/auth/users/<new_issuer_account_id>/federated-identity" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"issuer": "urn:herd:retired", "subject": "<new_issuer_account_id>"}'
curl -sS -X POST "$GW/api/auth/users/<new_issuer_account_id>/deactivate" -H "Authorization: Bearer $TOKEN"
```

The relink replaces the second account's identity with (`urn:herd:retired`, its own
account id). `urn:herd:retired` is a reserved issuer no accepted ID token ever carries
(a token's `iss` must equal `OIDC_ISSUER`, and auth accepts only an http or https URL
there), so nobody can sign in to that account any more, and
the person's `sub` under the new issuer is freed; the rewrite then gives that pair to the
first account. Never reactivate a retired account without relinking it first. Anything the person created in the second account stays there (nothing
moves ownership between accounts, and nothing deletes an account). When
`collisions_truncated` is true, clear the listed pairs and dry-run again for the rest.

### A user's first single sign-on login is refused as a collision

The person sees "Single sign-on failed. If this continues, contact an administrator."
Auth's log says why, without any claim value:

```bash
docker compose logs --no-log-prefix auth | jq -R 'fromjson? | select(.action == "login_failure" and .source == "oidc") | {timestamp, reason, user_id}'
```

`email_taken` for a person who has signed in with single sign-on before means their
provider now names them differently. If `OIDC_ISSUER` changed, follow the previous
section. Otherwise the provider reissued their `sub` (their account there was deleted
and recreated, or the provider was replaced), and their refused sign-in was normally
kept as a relink candidate against their HERD account.

A candidate proves only that SOMEONE signed in at the provider with an account carrying
that email; anyone who can do that can plant one. A token with no `email_verified`
claim is accepted and captured (only an explicit `false` is refused, before the
collision check), and Microsoft Entra ID normally omits the claim, so any provider
account carrying the email can plant a candidate. The person's own attempt may also
leave NO candidate: their provider email may no longer equal the account's, the attempt
may be refused as `username_invalid` or `email_unverified` before the collision check,
or the capture may fail (logged as `oidc_relink_candidate_capture_failed`); then the
only candidate in the minute could be someone else's. The checks below bind a candidate
to the person by time alone, which is why every precondition in step 4 is required. The
relink is the security step:

1. Find the account id: `curl -sS "$GW/api/auth/users?limit=500" -H "Authorization: Bearer $TOKEN" | jq '.items[] | select(.email == "<their email>") | .id'` (page with `skip` past 500 accounts).
2. Read its candidates and note `captured_total`:

   ```bash
   curl -sS "$GW/api/auth/users/<account id>/federated-identity/candidates" -H "Authorization: Bearer $TOKEN"
   ```

   The answer is `{"user_id", "captured_total", "candidates": [{"id", "issuer",
   "fingerprint", "created_at", "last_seen_at", "expires_at", "attempts"}]}`, newest
   first. A candidate lives 24 hours; the subject is never shown, only a fingerprint.
3. Agree a minute with the person over a channel that AUTHENTICATES them, chosen by
   you, not by them: in person with identification, or a call YOU place to a number
   already on file. A call the person places to a number of their choosing is not
   enough. Have them try to sign in once at that minute.
4. Read the candidates again. Relink only when ALL of these hold:
   - `captured_total` went up by exactly one, exactly one live candidate exists, and
     its `created_at` falls in the agreed minute;
   - at the provider you confirmed that exactly one provider account carries the email,
     and that it is the person's;
   - the person confirms, over the same authenticated channel, that they saw the
     sign-in failure page at that time;
   - auth's log has no `oidc_relink_candidate_capture_failed` line in the window
     (`docker compose logs --no-log-prefix auth | jq -R 'fromjson? | select(.action == "oidc_relink_candidate_capture_failed")'`).

   ```bash
   curl -sS -X PUT "$GW/api/auth/users/<account id>/federated-identity" \
     -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"candidate_id": "<candidate id>"}'
   ```

   The answer is the identity, `{user_id, issuer, subject, created_at, last_login_at}`;
   the relink discards the account's other candidates.
5. The person signs in again and lands in their account. Their old `sub` no longer
   signs in.

When more than one candidate is live, or `captured_total` grew by more than one, or the
only candidate's time does not match, or any other precondition fails, do NOT relink:
someone else may be signing in with an account carrying this email. Investigate at the
provider (which accounts hold the email, who created them). A candidate that is not the
person's is harmless as long as nobody relinks to it.

Any one provider account carrying the email can block this path indefinitely: it can
re-plant every 24 hours so that a second candidate is always live. A route to clear
candidates would not help, since re-planting is immediate. The way out is the typed-pair
relink below, with a subject read at the provider, or removing the rogue provider
account and repeating the agreed-minute check after its candidates expire.

Alternative, when the provider shows the person's `sub` (Keycloak: the user's ID;
Okta: the user's id; Dex: the unpadded base64url encoding of a protobuf message whose
field 1 is the user id and field 2 the connector id, as `dex_subject` in
`tests/integration/test_oidc_auth.py` computes it): relink by the typed pair, with the
issuer exactly as `OIDC_ISSUER` holds it:

```bash
curl -sS -X PUT "$GW/api/auth/users/<account id>/federated-identity" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"issuer": "<OIDC_ISSUER value>", "subject": "<new sub>"}'
```

To check that a typed `sub` is the same as a candidate, compare the candidate's
`fingerprint` with the pair's (next section). Microsoft Entra ID issues a different
`sub` per application and its portal does not show it; use the candidate path there.

The relink answers 404 `Relink candidate not found for this account` for a candidate
that expired or belongs to another account, 409 `Only a single sign-on account can be
linked to an identity` for a local or LDAP account, and 409 `This identity is already
linked to another account` when another account holds that pair (a second account: see
"If the rewrite refuses" above). Check the pair before every relink: whoever signs in
with it gets the account.

`email_taken` or `username_taken` for a person who never signed in with single sign-on
means a local or LDAP account created before the switch holds that email or username.
HERD does not link or convert such an account (ADR 0016, Out of scope), no candidate is
kept for it, and no route changes that. The person can be given a different email or
username at the provider, so the first sign-in provisions a new account; carrying the
old account's groups and ownership over is a manual step.

### A user's first single sign-on login is refused as `email_invalid`

The `login_failure` query under "A user's first single sign-on login is refused as a
collision" above shows the reason. It is `email_invalid` when the email the provider
sends (the claim `OIDC_EMAIL_CLAIM` names, default `email`) is not a plain address:
a space at either end, an invisible format character (a zero width space, a bidi
control), not exactly one `@` with text on both sides, or, since issue #1400, any
character outside ASCII, in the part before the `@` or after it. A control character
is different: a tab, a newline, any other C0 or C1 control (C1, U+0080 to U+009F, is
outside ASCII too), or a lone surrogate makes HERD treat the claim as absent, so the
log shows `email_missing` instead. The person sees the same failure page either way.

The ASCII rule keeps a look-alike (a Cyrillic or Greek letter, a fullwidth letter, an
accented letter) from becoming a second account that reads like someone else's, and
it also refuses a genuinely internationalized mailbox. HERD does not convert the
address: give the person an ASCII email at the provider, or point `OIDC_EMAIL_CLAIM`
at a claim that holds one. A domain written in its ASCII `xn--` form is accepted and
shown that way. The rule does not catch an all-ASCII look-alike (`rn` for `m`), nor an
ASCII email that imitates an account already holding a non-ASCII one, which is still
provisioned as a separate account.

The rule applies only to a first sign-in: an account created with a non-ASCII email
before it keeps signing in. To find such accounts, in a UTF-8 database (check with
`SHOW server_encoding;`), run in `docker compose exec postgres psql -U "$POSTGRES_USER"
-d "$POSTGRES_DB"`:

```sql
SELECT id, auth_source FROM auth.users WHERE octet_length(email) <> char_length(email);
```

For an `oidc` account in that list, a sign-in from a second identity carrying the same
email (for example after the provider reissued the person's `sub`) is now refused as
`email_invalid`, not `email_taken`, so no relink candidate is kept for it. Recover such
a person with the typed issuer-and-subject relink in "A user's first single sign-on
login is refused as a collision", with a `sub` read at the provider.

### Sessions after a relink or rewrite

Neither route revokes a session. A sign-in already in flight when a relink or rewrite
commits is refused (IAM-OIDC-39), but tokens issued before it keep working for their
lifetimes: an access token for `AUTH_ACCESS_TOKEN_EXPIRE_MINUTES` (default 30) plus 10
seconds, and a refresh token for up to `AUTH_REFRESH_TOKEN_EXPIRE_DAYS` (default 7)
through rotation. If a relink may have let the wrong person in, deactivate the account
(`POST /api/auth/users/<id>/deactivate`): while it is inactive, auth refuses its
refresh tokens and every auth route. Deactivation revokes nothing, though: reactivating
the account lets every unexpired refresh token work again. Keep it deactivated until
`AUTH_REFRESH_TOKEN_EXPIRE_DAYS` have passed since the doubtful relink, then reactivate
it and relink it correctly. Other services trust an access token until it expires
whatever auth decides.

### Comparing fingerprints

Audit lines never hold an issuer or a subject. A relink line (`action`
`oidc_identity_relink`) carries `old_fingerprint` and `new_fingerprint`, the
fingerprints of the pairs before and after; a rewrite line (`oidc_issuer_rewrite`)
carries `old_issuer_fingerprint` and `new_issuer_fingerprint`; a candidate's
`fingerprint` is its pair's. To learn whether a suspect pair or issuer is the one in a
line, compute its fingerprint inside the auth container, which holds the key:

```bash
docker compose exec auth python -c "import sys; from app.services.federated_identity_service import identity_fingerprint; print(identity_fingerprint(*sys.argv[1:]))" '<issuer>' '<subject>'
```

Pass one argument for an issuer and two for a pair. A fingerprint is HMAC-SHA256,
truncated to 16 hex characters, under a key derived from `AUTH_SECRET_KEY`, so only a
holder of that secret can compute or test one; rotating `AUTH_SECRET_KEY` changes every
fingerprint, and lines from before a rotation cannot be compared with values computed
after it.

## Backup and restore

The steps for a new machine, in order on one page, are in [RECOVERY.md](RECOVERY.md).

What to preserve:

- **Postgres data**: a single Docker volume (`postgres-data`) holding one database with one schema per service. Dump via `pg_dump`:
  ```bash
  docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > backup-$(date +%Y%m%d).sql
  ```
  A complete dump file ends with a `PostgreSQL database dump complete` line. Check for it when you make the dump, since a dump that was cut short can load without an error:
  ```bash
  tail -n 10 backup-YYYYMMDD.sql | grep 'database dump complete'
  ```
  Restore into an EMPTY database. The dump creates every schema and table itself and removes nothing, so in a database whose services have already started (a fresh stack after its first `make up` included) `psql` reports `already exists` errors, goes on, and leaves the rows that were there: tables that hold a row with the same key get none of the dump's. Before you start:
  - The steps below DELETE the current database. If it still answers, dump it first, under another file name than the dump you are restoring.
  - Put back the `.env`, the config volume, and the driver storage that belong to the dump (the next three items). A driver whose stored file is not the one the restored database records does not load (`driver load failed: DriverDigestMismatchError`). The stack must use the `POSTGRES_USER` the dump was made with, because the dump names it as the owner of every table.
  - Use the release that wrote the dump or a later one. A dump from an older release is upgraded when the services start ([Upgrade path](#upgrade-path)); a service refuses to start on a schema a newer release wrote.

  Run the commands one at a time, and go on only when the last one succeeded (under `make prod` add `-f docker-compose.yml` after `docker compose`):
  ```bash
  docker compose stop                    # no service may write during the restore
  docker compose up -d --wait postgres   # returns once Postgres answers
  docker compose exec -T postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d template1 -c "DROP DATABASE IF EXISTS \"$POSTGRES_DB\" WITH (FORCE)" -c "CREATE DATABASE \"$POSTGRES_DB\""'
  docker compose exec -T postgres sh -c 'psql -v ON_ERROR_STOP=1 --single-transaction -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -' < backup-YYYYMMDD.sql
  docker compose exec -T postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f /docker-entrypoint-initdb.d/init.sql'
  ```
  The dump is loaded in one transaction, so a load that fails leaves the database empty. If a command fails, do not run the ones after it and do not start the stack: once the last command has run on an empty database, the services would set up a new, empty installation there. Fix the cause and repeat from the `DROP DATABASE` command, not from the top: a database without the service schemas makes Postgres unhealthy, and `--wait` then fails.

  The last command sets the database's default search path, which a dump does not carry; its schemas already exist and are skipped. Then start the stack with `make up` or `make prod`.

  A restore changes the database only, not the equipment. A cross-connect, VLAN membership, route, or dynamic instance that HERD made after the dump was taken stays where it is, and the restored database has no record of it: check the switches and hypervisors for what was booked since. Under `make prod` the broker's messages stay too (the `nats-data` volume). Execution drops a waiting reservation event when the restored database does not have that reservation, or has it in a status the event does not fit (log action `nats_event_unverified`).
- **`.env`**: it holds `SECRETS_KEK`, without which the stored secrets in the dump cannot be decrypted. Keep it apart from the dump. With another key the secrets service refuses to start on the restored database, even one that holds no secret, and Traefik, which waits for it, does not start either. If you rotated the key after the dump, set `SECRETS_KEK_PREVIOUS` to the key of the dump's time before you start the stack ([Secrets-service key rotation](#secrets-service-key-rotation)).
- **Config volume** (`herd-config`): holds `config.json` and `config_auth.json`. Copy the contents out:
  ```bash
  docker compose cp config:/data/herd-config ./herd-config-backup
  ```
  Copy them back with `docker compose cp ./herd-config-backup/. config:/data/herd-config/`, then run the `chown` command in [Upgrade path](#upgrade-path): the config service must own the files to read the password file and to write them all. While it cannot read the password file it refuses every sign-in to the configuration page.
- **Driver storage**: either the `driver-storage` Docker volume (default local filesystem at `/data/drivers`) or your MinIO bucket if configured. Back up with `docker compose cp` or MinIO's replication.
- **Uploaded topologies, reservations, etc.**: all in Postgres; covered by the DB dump.

Test restore at least annually on a throwaway stack.

## Log inspection recipes

Every backend service but config emits JSON logs via `herd_common.logging.setup_logging`; config logs plain text, its own lines at WARNING and higher only, between the web server's `INFO:` lines (one per request), so read it with `docker compose logs config`. Per-service tail plus `jq` filter is usually enough:

```bash
# --no-log-prefix strips the "container | " prefix so jq can parse the lines;
# jq -R 'fromjson?' skips any non-JSON lines (postgres, nats, traefik).

# Errors in the reservations service
docker compose logs reservations --no-log-prefix --tail 1000 | \
  jq -R 'fromjson? | select(.level=="ERROR")'

# The reservation actions named reservation_... (create, update, cancel, ...) in the last 500 lines;
# a scheduled activation is named scheduled_..., a provision timeout provision_timeout_failed
docker compose logs reservations --no-log-prefix --tail 500 | \
  jq -R 'fromjson? | select((.action? // "") | startswith("reservation_"))'

# All 5xx responses across every service
docker compose logs --no-log-prefix --tail 2000 | \
  jq -R 'fromjson? | select((.status_code // 0) >= 500)'

# NATS DLQ routings from execution
docker compose logs execution --no-log-prefix | \
  jq -R 'fromjson? | select(.action == "nats_dlq_exhausted" or .action == "nats_dlq_permanent" or .action == "nats_poison_message")'

# Slow requests (over 1s)
docker compose logs --no-log-prefix --tail 5000 | \
  jq -R 'fromjson? | select((.duration_ms // 0) > 1000)'

# The wiring retry tick's per-tick line from execution
docker compose logs execution --no-log-prefix --tail 2000 | \
  jq -R 'fromjson? | select(.action == "wiring_retry_tick")'

# Ended reservations still holding wiring that is not RELEASED (issue #1501)
docker compose logs execution --no-log-prefix --tail 2000 | \
  jq -R 'fromjson? | select(.action == "wiring_frozen_unsettled")'
```

The `wiring_retry_tick` line carries these fields. `rows_due` is the rows the tick selected this time, at most `WIRING_RETRY_BATCH_SIZE` per ledger. `skipped_not_retryable` and `skipped_frozen` count selected rows that the tick's two Python checks set aside before any drive (a pinned not-retryable reason; a build row of a frozen reservation); the selects apply the same two rules, so this happens only to a reservation frozen between the select and the check, and both are normally 0. `settled_owing_nothing` counts the rows the tick settled with no driver call because they owed a switch nothing (a Layer 1 hop that no switch was asked to connect and a join that was given no VLAN number, of an ended reservation), and `ended_allocations` the VLAN allocations of ended reservations that no row named, which it asked to be released; both are at most a batch a ledger, normally 0, and `null` when a step it counts raised (WIRE-RETRY-33). Every other selected row is handed to its layer's retry, and `rows_retried` (and `l1_rows_retried`, `l2_rows_retried`, `l3_rows_retried`) counts those rows, whether or not a driver call was made for them; each lands in exactly one of `reconnected`, `released`, `superseded` (settled with no driver call), `in_progress` (the manual retry held the row), or `still_failed`. `still_failed` therefore includes rows the tick selected and left unchanged with no driver call, for example build rows whose intent could not be read while cabling or inventory was unreachable, rows a stale-intent check parked for release, and the rows counted in `skipped_upstream` and `skipped_error`. `skipped_upstream` counts the rows, across the three ledgers, that the tick left unchanged because an upstream read (a switch or its template from inventory, or for L2 the fabric lookup) failed inside their reservation's apply; only that reservation is passed over (for the fabric lookup only its joins, its removals are driven), the rest of the batch is driven, and each such reservation gets one warning with action `wiring_retry_reservation_upstream_failed` (`reservation_id`, `layer`, `error_class`, `rows_unchanged`) (issue #1204). `skipped_error` counts the L2 rows left with their attempts and reason because any other exception ended their reservation's apply (a database error, or a ledger write that lost to other writers on every round); only that reservation is passed over, and it gets one warning with action `wiring_retry_reservation_apply_failed` and the same fields (issue #2232). The row that met the exception may keep the tick's drive claim, so ticks leave it out, and a manual retry reports it `in_progress`, until the claim expires. No attempt is counted for such an exception, so a row whose apply raises every time never reaches the attempts cap and takes a batch slot on every tick that selects it. When `skipped_error` stays above zero and the warnings name the same reservation, read `error_class`: for a database error (`OperationalError`, `InterfaceError`) check PostgreSQL; `LiveRowWriteRefused` means other writers kept changing the row, and clears once they stop; for any other class, run a manual retry of that reservation, and if it reports the row `in_progress`, run it again once the row's drive claim has expired, since until then the row is not driven. A manual retry that drives the row and meets the same exception answers 503, and execution logs `Exception in ASGI application` with the traceback, which the tick's line does not carry, for a bug report. When the read-back after the applies fails too, the tick logs none of these warnings, only `wiring retry tick: L2 reattempt failed; rows stay FAILED`, with `skipped_error` at 0. An allocation that a join of the raised apply may have used stays `ACTIVE` until a later pass uses or releases it. A pending L2 join whose component has no free VLAN number gets one warning with action `wiring_retry_allocation_refused` (`reservation_id`, `switch_id`), and the rest of the batch is driven (issue #2190). Normally one attempt is counted on its row, and it is in `still_failed`. When another pass holds the row, or has written it since this tick read it, this tick counts no attempt on it, and it is counted by what it is at the end of the tick: `in_progress` while it is held, `reconnected` or `released` when a save joined the port or dropped it, else `still_failed`. While the L2 retry releases the allocations of rows it found superseded, an inventory read (the switch or its template) that fails is caught inside that release for the one allocation it concerns and logged with action `vlan_delete_upstream_failed` (issue #1209), and a failed cabling fabric lookup there is logged with action `vlan_delete_unjudged` (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for both); the tick keeps a backstop around the release, so an error that still escaped it would leave the outcomes standing and log one warning with action `wiring_retry_superseded_release_upstream_failed` (`layer`, `error_class`, `allocation_count`). A row deleted before the read-back is counted in `rows_due` only, and so are all of a layer's rows when that layer's retry raises anything those catches do not take (logged as `wiring retry tick: L<n> reattempt failed; rows stay FAILED`); `skipped_upstream` and `skipped_error` keep the rows they had already counted for that layer. `excluded_not_retryable` and `excluded_frozen` count the `FAILED` rows under the attempts cap that the selects leave out, across the three wiring ledgers: rows with a pinned not-retryable reason, and build rows of ended (frozen) reservations. They are a standing population, repeated on every tick, and they no longer take up the batch (issue #1190); `null` means the count could not be read on that tick. `frozen_unsettled_reservations` (issue #1501) counts the reservations whose wiring was frozen (the reservation ended) an hour or more ago and that still hold a row that is not `RELEASED` in any wiring ledger, VLAN allocations included, on every tick, and `null` means it could not be read. While it is above zero the tick also logs one `WARNING` line with action `wiring_frozen_unsettled` (the ids of at most ten of them, newest freeze first, and the row counts per ledger) when the set or its counts change, and at most once an hour otherwise; that is per replica that runs the tick, and since the record of the last line is kept in the process, a restart logs it again on the first tick. `defines_due` counts the VLANs the tick took up that are still to be created on a switch between a reservation's ports, where no port row waits for them, and `defines_made` those that were there at its end (WIRE-VLAN-15); they are in none of the counts above, a switch that goes on refusing is taken up until its attempts reach `WIRING_RETRY_MAX_ATTEMPTS`, and what ends a reservation's turn early gets one warning with action `wiring_retry_define_failed` or, when its topology could not be read, `wiring_retry_define_intent_unread` (`reservation_id`, `error_class`). The line is logged at `INFO` while `rows_due`, an excluded count, `settled_owing_nothing`, `ended_allocations`, or `defines_due` is above zero and at `DEBUG` otherwise. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for what to do about excluded rows and the `wiring_frozen_unsettled` line.

Configure verbosity per service via `LOG_LEVEL` (default `INFO`; use `DEBUG` for investigations and remember to turn it back down).

Log rotation (issue #1352): every service in every compose file the repository ships uses Docker's `json-file` driver with `max-size: "10m"` and `max-file: "5"` (the `x-logging` anchor at the top of each file), so each container keeps at most five files of 10 MB, 50 MB in all, and `docker compose logs` reaches back only that far. Before #1352 no service set a limit, and a container's log grew until the disk filled unless the host's `daemon.json` set one. A changed logging block applies when the container is recreated (`docker compose up -d`), not on a restart; Traefik's access log (`--accessLog=true`, one line per request) is the fastest to rotate.

## Healthchecks and monitoring

- `docker compose ps` shows per-container health. Unhealthy containers need a logs inspection.
- Every backend service exposes `GET /health`, reachable through the gateway at `https://<host>/api/<svc>/health` (e.g. `curl -k https://localhost/api/auth/health`, or `curl -k "$(make -s gateway-url)/api/auth/health"` when `HERD_GATEWAY_BIND` binds the gateway to one address and `localhost` is refused). From inside a container use `docker compose exec <svc> python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/health').status)"`; the service images do not ship curl.
- `/health` is a liveness answer only: it returns a constant 200 `{"status": "ok", "service": "<name>"}` and checks no database, broker, or peer service, so it stays 200 while Postgres or NATS is down. The compose healthchecks call it, so a container marked healthy in `docker compose ps` is serving HTTP, nothing more; read the service logs for dependency failures. There is no readiness route.
- Live API pages: `https://<host>/api/<service>/docs` (Swagger UI) and `https://<host>/api/<service>/redoc` (ReDoc), built from the description at `https://<host>/api/<service>/openapi.json`; the AI service is at `/api/ai` and the versioned API at `/api/v1`. Reading them needs no sign-in, and most of the routes they describe need a bearer token. Each page loads its script from a public host (`cdn.jsdelivr.net`), so a browser that cannot reach it shows an empty page; the description itself needs no public host.

There is no built-in Prometheus/Grafana stack; roll your own based on the JSON logs and `/health` endpoints.

## Scaling and sizing

- Postgres: single node by default. Horizontal scaling would require adding a pooler (PgBouncer) and replication; not in the default compose. Execution's wiring pass lock is a session-level advisory lock held on a connection of its own (issue #2115), so it needs session pooling or a direct connection: behind a pooler in transaction mode the pass's held check can run on another server connection than its lock, reads the lock as lost, and stops the pass, and its unlock can miss the lock the same way. The startup schema lock (`herd_common.schema_init`) and auth's LDAP sync lock are session-level advisory locks too, each on a connection of its own, and a transaction-mode pooler can split their lock and unlock across server connections in the same way. If auth's LDAP sync lock connection is lost mid-run (a Postgres restart or failover, a network drop, `pg_terminate_backend`, or an `idle_session_timeout` set for auth's role), Postgres releases the lock and another auth replica can start a run. Like a wiring pass, the run checks for this (before each mapping, before the deactivation sweep, and before the sweep's writes; a check with no answer within 5 seconds counts as lost) and stops there (IAM-SERIAL-5, issue #2193): the LDAP Sync page shows it `failed` with the error `stopped early: the run lost its database lock; changes already made are kept, and the next run does the rest`, and auth logs the WARNING `ldap_sync_run_lock_lost` (the run id, the step, and an exception's class name), then `ldap_sync_advisory_unlock_failed` when the lock's connection was gone. A run writes its row on a new connection when its own is gone, and tries for 10 seconds (IAM-RUN-7, issue #2255). If Postgres is still down or out of reach after that, or took more than 5 seconds for every try, the row stays `running` until a run that starts after `LDAP_SYNC_RUN_STALE_SECONDS` marks it `failed` with `run did not finalize (process died mid-run)`; how the run really ended is in auth's log, by the row's `run_id`: `ldap_sync_run_finished` (INFO) and `ldap_sync_run_finalize_commit_failed` (ERROR) both have its status and its counts. A FATAL `terminating connection due to idle-in-transaction timeout` in Postgres's log at the end of a run is the run's own bound: Postgres ends the session of that last write when it hears nothing from it for 3 seconds, so after a network drop the next try can have the row. One such run needs no action while the interval loop is on (`LDAP_GROUP_SYNC_ENABLED=true`): the next tick does the rest. With the loop off, press Sync now. After a network drop Postgres can keep the old session and its lock for a while, and until it drops them every new run is refused as busy. If every run ends that way, read `error_class` in the WARNING. `TimeoutError` means the check had no answer within 5 seconds, so the lock may never have been lost: Postgres, or the network to it, is too slow. The bound is not a setting, so find what slows Postgres (its host's processor and disk, long queries in `pg_stat_activity`) or the network, then sync again. Anything else means something ends or splits the lock's connection: it sits idle between the checks, so an `idle_session_timeout` on auth's role that is shorter than one mapping or one directory listing takes, or a pooler in transaction mode. Set the timeout to 0 for that role, or point auth at Postgres directly. A lock lost inside one mapping is noticed only at the next check, so for that long two runs can overlap.
- Database connections (issue #1352): each of the eleven database services pools at most `DB_POOL_SIZE + DB_MAX_OVERFLOW` connections per replica, 5 + 10 by default, so 11 x (5 + 10) = 165. The connections below are opened outside the pools and count against Postgres `max_connections` (200 in compose) as well:

  | Opened by | For | At most | How long |
  |---|---|---|---|
  | reservations, inventory, execution | the outbox relay's `LISTEN` (issue #682) | 1 per replica | as long as the service runs; none with `OUTBOX_WAKE_ON_WRITE=false` |
  | execution | the lock of a running wiring pass (issue #2115): the consumer's pass, the wiring lag sweep's, and a manual retry's while it creates VLANs a reservation is still owed (WIRE-VLAN-15), one at a time | 3 per replica | while the pass runs |
  | auth | the lock of an LDAP sync run (issue #2175) | 1 per replica | while a sync run starts or runs; none outside `AUTH_METHOD=ldap` |
  | postgres | the compose health check (`pg_isready`, then `psql`) | 1, more if checks time out: a check that does can leave its session open | a moment every 10 seconds |

  With one replica of each service that is 8, so 165 + 8 = 173 when every pool is full, and 200 - 173 = 27 are left for psql, `make migrate`, `pg_dump`, and test harnesses. An extra replica of execution adds 15 + 4 = 19, one of auth, inventory, or reservations 15 + 1 = 16, and one of any other database service 15. Only one auth replica at a time runs a sync, but another one that tries opens its connection to find the lock taken, and closes it at once.

  | Extra replicas, default pools | Connections | Against 200 |
  |---|---|---|
  | one execution | 173 + 19 = 192 | fits |
  | one auth | 173 + 16 = 189 | fits |
  | two of a service that opens none outside its pool | 173 + 2 x 15 = 203 | over |
  | two auth | 173 + 2 x 16 = 205 | over |
  | one execution and one auth | 173 + 19 + 16 = 208 | over |
  | two execution | 173 + 2 x 19 = 211 | over |

  So at the default pools one extra replica of any service fits and no two do. For two, set `DB_MAX_OVERFLOW=9`, which covers even two of execution (13 x (5 + 9) + 8 + 2 x 4 = 198), or raise `max_connections` in the postgres `command` of `docker-compose.yml` (220, for example), which takes effect when the postgres container is recreated (`docker compose up -d postgres`). For more replicas, keep the number of database service replicas times (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`), plus the outside connections of every replica, plus 1 for the health check, under `max_connections`.

  Nothing fails while the pools stay short of full: a stack at rest held 18 connections when measured. When they fill past the limit, a new connection is refused with `sorry, too many clients already`: a request that needs one answers 500, a wiring pass or an interval LDAP sync that cannot open its lock connection fails and is tried again later (`ldap_sync_interval_tick_failed` for the sync, at the next interval), sync-now answers 500, and the health check's `psql` fails, so Postgres is marked unhealthy after five such checks in a row.

  Not in the sums: at its start a service that creates its schema opens one connection outside its pool (the schema lock), and one that upgrades it two (the lock and `env.py`'s). Its pool then holds one, so at most 3 in all, fewer than its full pool at the defaults; a restart adds to the sums only while the old and the new container run side by side, when the new one counts as an extra replica. `docs/ENV_VARS.md` has the variables.
- Services are stateless; scale by bumping `replicas` in compose and putting Traefik or another load balancer in front. Today they run 1x each. A load balancer, in front of the services or between them (HERD's compose files put none between them), must not answer 503 for a request it has already passed to a backend: the AI commit and several pages read a 503 as a refusal that did nothing, so a booking that was made or a configuration that was sent would be shown as refused. When a backend goes away in the middle of a request, Traefik 3.8.3 answers 502, which is right, and Envoy 1.31 answers 503 by default, which is not (`docs/specs/ai-features.md`, AI-COMMIT-23).
- Health polling scales horizontally (issue #24): run extra execution replicas with `EXECUTION_POLLER_ONLY=true` (background machinery only, no API routers) and set `HEALTH_POLL_SCHEDULER_ENABLED=false` on the API replicas for a clean split. Concurrent pollers against one schema are safe: due rows are claimed via `SELECT ... FOR UPDATE SKIP LOCKED` plus a conditional update, so two replicas never poll the same device. Bound each replica with `HEALTH_POLL_BATCH_SIZE` and `HEALTH_POLL_MAX_CONCURRENCY`, and watch the per-tick `health_tick` log to decide when to add a replica: `rows_due` minus `rows_unregistered` minus `polls_fired` is the number of polls a tick left waiting (with several pollers, some of those a peer took). `rows_unregistered` counts the due rows of devices missing from this replica's poll registry (no poll interval, or deleted), after the tick asked inventory about up to 500 of them; they never delay the poll of a device the registry lists, so many of them call for no replica (OPS-POLL-4). Until a replica has read the registry once since it started, every due row counts as unregistered and no poll starts: `rows_unregistered` then equals `rows_due`, and the polls wait for that read from inventory, not for a replica. Each replica reads the registry on its own schedule, and a replica whose last read is older than a device's poll interval does not put the device's poll off: when the device's row is due, inventory's answer about it names the interval, and the replica polls the device in the same tick or, past `HEALTH_POLL_BATCH_SIZE`, in its turn (issue #2216). So a new device is due for its first poll as soon as a booking inserts its health row, and otherwise at most one `HEALTH_POLL_REGISTRY_REFRESH_SECONDS` after it got its poll interval, with any number of replicas. In four cases a health row that is already due is still put off: inventory does not answer the question (one `device_absence_unknown` warning); inventory is not yet upgraded to the release that names the interval (upgrade inventory first or with execution); the replica stops, as in a rolling restart, after it put the row off and before it gave the due time back; or the write that gives it back fails (one `health_row_left_put_off` error). The row is then due again, for every replica, at the latest one such period after the tick that put it off, and the row of a device that was never polled already at the next successful registry read, of any replica, that lists the device (issue #2277). So the device is still due for its first poll at most one period after it got its poll interval, unless that read fails, or cannot make the row due: another writer holds the row's lock at that moment, or the write fails (one `health_polls_not_pulled_closer` error). Only then can it be almost two periods, and later still if that goes on and the row is put off again. When the registry route fails and the batch route answers, polls go on for every device that has a poll interval and a health row; a new device with no row waits for a registry read that succeeds, or for a booking.
- NATS JetStream is a single node. Under `make prod` message persistence is in the `nats-data` volume; the dev and gate stacks keep JetStream state in an unmounted directory, so it does not survive a recreate (see JetStream durability above). For HA, cluster three NATS nodes.
- ai-orchestrator runs with `mem_limit: 2048m` and `restart: unless-stopped` (issue #1202), and with `init: true` (issue #1747), so a process a reader child started and left running is reaped once the group kill ends it rather than staying defunct under the service. Each uploaded PDF is read in a child process capped by the kernel at 512 MiB of address space, 20 CPU seconds, and 30 seconds of wall time, at most two at once and one per user. Each uploaded tgz or tar.gz is read in a child process of its own kind, capped at 192 MiB of address space, 5 CPU seconds, and 15 seconds of wall time, one per user (issue #1409); every other upload type is read inside the service. At most two reads that are not PDFs, tgz children included, run at once. The limit is the sum of two PDF children (1024 MiB), two of those other reads at 192 MiB each (384 MiB), the uploads of the up to 20 requests holding or waiting for a reader (500 MiB), and the service itself (about 128 MiB). A refused read is a 400 to the user (a 503 when the reader is busy) and one `WARNING` log line, `pdf read refused`, `tgz read refused`, or `file read refused`, with an `outcome` field (`memory`, `killed`, `cpu`, `deadline`, `parse-error`, `unavailable`, `refused` for a tgz past one of its fixed ceilings, `busy`, or, for the 500 cases, `start-failed`, `limits-failed`, `malformed`, `failed`); the file's content is never logged. Many `busy` lines mean more uploads than two readers serve (or one user sending PDFs, or tgz files, in parallel, which is refused); many `start-failed` or `limits-failed` lines mean the container cannot start or limit a child (a seccomp or ulimit policy refusing `setrlimit` or `pidfd_open`, or, only on an interpreter without `os.pidfd_open`, which the images' Python is not, a process limit refusing the thread that watches the child). At shutdown the service waits up to 5 seconds for a reader child still starting or being reaped, then kills every reader child left (issue #1741); a `capped child drain: <n> start(s) and <m> reap(s) still pending after 5 s` WARNING means that wait ran out, and the stop may then last until Docker's kill at the end of the 30-second stop grace period. Before that, a stop gives the requests in flight 10 seconds and then cancels them, and waits up to 5 seconds for the assistant turns among them to be recorded; an `ai_assistant_turns_not_ended` WARNING means that wait ran out, and a configuration version or a dry run such a turn made is then listed on the device's page but not in its conversation. A PDF or tgz read refused at a resource limit costs the user 20,000 tokens of `AI_DAILY_TOKEN_QUOTA` when a quota is set. If the container reaches its memory limit, the kernel kills a process in it; a killed reader answers the "ended by the kernel" 400, a killed service restarts under the restart policy (`docker compose ps` shows the restart count). The limits are constants, not settings (`docs/specs/ai-features.md`, AI-UPLOAD-19, AI-UPLOAD-22, AI-UPLOAD-25, and AI-UPLOAD-26).
- Auth checks passwords on its own pool of bcrypt worker threads, `AUTH_PASSWORD_HASH_THREADS` (0 by default: half the CPUs the auth container may use, between 1 and 4, counting a cgroup CPU quota rounded up when one can be read; a set value above those CPUs is lowered to them with a WARNING `password_hash_threads_lowered`, and a container under a CPU quota that auth cannot read may set the value explicitly); each thread takes up to one core while it hashes, about a fifth of a second per login at cost 12, so the pool answers roughly five logins a second per thread, and every other auth route keeps answering however busy the pool is. A login or registration that waits 5 seconds without a free thread is answered 503 `Too many password checks in progress; try again shortly` with `Retry-After: 5` (the login page shows `Could not reach HERD. Try again in a moment.`); many such 503s in the access log mean more logins than the pool clears, from many addresses at once (one address is held to its own allowance, below). Raise the thread count if the host has idle cores, and look for a flood in the access log. Separately, each source address may make `AUTH_LOGIN_MAX_ATTEMPTS` password attempts at once (60 by default), refilling evenly over `AUTH_LOGIN_WINDOW_SECONDS` (60): successes count, an admin-token registration does not, and past the allowance the answer is 429 `Too many attempts; try again later` with `Retry-After`. A source that starts being refused logs one WARNING with action `auth_login_limited` and its address (`docker compose logs auth --no-log-prefix | jq -R 'fromjson? | select(.action == "auth_login_limited")'`). The source is the address Traefik saw, so users behind one NAT or proxy share an allowance; raise the two settings for such a site. The counts live in the auth process (a restart clears them; replicas count separately) (`docs/specs/identity-and-access.md`, IAM-LOGIN-7 and IAM-HASH-7).
- Execution runs with `pids_limit: ${EXECUTION_PIDS_LIMIT:-1024}` and `init: true` (issue #1747): the kernel holds the execution container to at most 1024 processes and threads, the service's own and every driver child's and what they start, counted for that container alone, and Docker's init, as PID 1, reaps the processes a driver started once they are killed with its call (a defunct process still counts). It is the bound that stops a driver that starts processes or threads without bound: its next start is refused, and a run whose driver raises on that refusal is `FAILED` with `driver could not start a thread or process: a limit refused it (EXECUTION_PIDS_LIMIT, DRIVER_RLIMIT_NPROC, DRIVER_RLIMIT_AS_BYTES)`. The default fits the service's own threads (at most 80), the health check and a pip install (8), and 32 driver calls at once of 16 tasks each (512), with 424 to spare; raise it for drivers that start many threads each. While a runaway driver holds the container at the limit: another driver call is `FAILED` with `driver not started: the execution service could not start a thread or process (EXECUTION_PIDS_LIMIT)`, an authenticated API request that needs a new worker thread fails, and the container's health check cannot start its probe. That lasts until the runaway's call ends and its process group is killed, at the latest at the call's timeout, the longest of which is `RECIPE_TIMEOUT_SECONDS` (300) for a recipe step (`EXECUTION_TIMEOUT_SECONDS`, 30, for other actions; 10 for `status`). A probe that cannot start counts as a failed one, and five in a row, about 75 seconds, mark the container unhealthy; Traefik then routes nothing to execution (the gateway answers no `/api/execution` request) until a probe passes again, and nothing restarts an unhealthy container. A process the driver moved to a session of its own survives the call and keeps its share: if `docker stats --no-stream` still shows the execution container near its PIDs limit after the call has ended, run `docker compose restart execution`. At startup the service logs `Process bound: container task limit ...` at INFO and a WARNING `No process bound is in force` when it finds none (the limit removed with 0 or -1, a daemon that dropped it, or a bare process run). `docker inspect --format '{{.HostConfig.PidsLimit}}' <execution container>` shows the value in force; a daemon without the cgroup `pids` controller (`docker info` shows `PidsLimit: false`; rootless Docker on cgroup v1 or without systemd) drops the limit with a warning, and then `DRIVER_RLIMIT_NPROC`, under a uid of the service's own, is the only bound. `DRIVER_RLIMIT_NPROC` is 0 (off) by default since #1747: it counts the uid's processes and threads across the whole host, so the 1024 it had failed drivers whenever other stacks or logins on the host ran that many as uid 1000 ([ENV_VARS.md](ENV_VARS.md)).
- Execution service's driver cache (`/data/driver-cache`) grows with driver churn; size the volume accordingly. Each driver is extracted into its own directory, `<driver id>-<random hex>` (issue #1097); a new package version replaces the old directory on its next load. The driver's published config schema is captured by that load only, and a schema the load refused stays refused for that archive across restarts and, unless a release says otherwise, HERD upgrades; an archive with another SHA256 is read again ([DRIVERS.md](DRIVERS.md), "What a published schema may be").

## Disaster scenarios

### Postgres is down

- Every service with a database (all but config) keeps running and keeps answering `GET /health` with 200, since that route checks nothing; every request that needs the database fails until Postgres is back.
- A service that starts or restarts while Postgres is down fails during startup (its schema check cannot connect) and exits; its `restart: unless-stopped` policy restarts it until Postgres answers.
- Config service keeps running (no DB).
- Recover: bring Postgres back up, let the services auto-recover. No manual intervention needed for the app; replay any lost transactions from backups if data was corrupted.

### NATS is down

- Reservations service still accepts writes. Lifecycle events are written to the transactional outbox in the same transaction as the state change (issue #21), so nothing is lost while NATS is unreachable; the relay just cannot publish them yet.
- Execution service can't consume events during the outage, so L1/L2 driver operations are NOT triggered yet; a reservation goes `ACTIVE` but its devices are not configured on real hardware until events flow again. Health-transition events are likewise buffered in the execution outbox.
- Inventory service still accepts config-version writes. Each committed config version's activity event is written to inventory's transactional outbox in the same transaction as the version (issue #1945), so nothing is lost while NATS is unreachable; reservations just does not count that activity until the event is published.
- Recover: bring NATS up. The per-service outbox relays reconnect and drain their unpublished rows on the next tick after NATS is reachable again (at most `OUTBOX_RELAY_TICK_SECONDS` later; the issue #682 wake path is deliberately ignored while the relay is waiting out an outage), so reservation, health, and config-version activity events are delivered once (not lost), just delayed. No manual catch-up event is needed for these streams.
- A service that STARTED while NATS was down is different: its first connect gives up after a few tries (about 10 seconds; issue #1083), it logs `NATS unavailable (<class>); ...` (reservations, and inventory, whose line ends `events wait in the outbox until the service is restarted with the broker reachable`) or `NATS connect failed (<class>); not running: ...` (execution, notifications, integration, naming each durable consumer that is not running), and finishes starting. Reservations, inventory, and execution then stay without NATS until they are restarted: after NATS is back, restart each of them that logged its line (`docker compose restart <svc>`). Notifications, integration, and reservations' two activity consumers, which have a connection of their own, need no restart (issue #1350): their line says `The start is retried in this process ...`, they retry the connect in the background, waiting 1 second and then twice as long each time up to 60 seconds, and log their `... consumers started ...` line once NATS answers. While the retry keeps failing they log a `NATS consumers still not running <n> seconds after the first failed start: ...` reminder five minutes or more apart, so a service whose consumers are still down says so in its recent log. Either way the outbox rows and the durable consumers' unacknowledged messages are kept (a stream keeps a message up to `NATS_STREAM_MAX_AGE_SECONDS`, 7 days by default), so nothing is lost and no event needs a manual replay as long as the consumers start again within that max age; a message older than the max age is removed from its stream unread. A max age set very short (any whole number of seconds from 1 is accepted, issue #1763) makes that window as short. A connection that was established before the outage reconnects by itself, without limit.
- Execution, notifications, integration, or reservations (for its activity consumers) can instead log `NATS consumer setup failed for durable <durable> on stream <stream> (<class>); not running: ...; still running: ...` (issue #1418; for a JetStream API error the parentheses also hold its code, as `(NotFoundError, err_code=10059)`): the broker answered but creating or binding a durable consumer failed. The connection is kept and every consumer listed as still running keeps working. Execution does not retry the setup: restart it once the cause is fixed. The others retry the setup of the consumers not running in the background on the same schedule as the connect (issue #1350), so once the cause is fixed they start with no restart. Either way the consumers listed as not running pick up every event published meanwhile that is still within the stream's max age. Do not replay those events by hand; that would deliver them twice. A `JetStream stream <stream> could not be checked or created (<class>)` line before it means the stream itself was missing or the broker refused the check.
- Reservations can instead log `JetStream stream HERD_RESERVATIONS could not be created or updated (<class>); ...` (RES-EVENT-5): the broker answered but the stream create or update failed. That service keeps its connection and needs no restart; its relay publishes as soon as the stream exists (execution's consumer also creates it). Until then the relay retries the oldest unpublished event every tick and every later event waits behind it in the outbox (issue #1972). Execution can likewise log `JetStream stream HERD_HEALTH could not be created or updated (<class>); ...` (OPS-NATS-4): its one outbox carries health and activity events, so while `HERD_HEALTH` is missing the relay stops at the oldest unpublished health event and every later execution event, the activity events that feed a reservation's activity read (RES-ACTIVITY-8) included, waits behind it until the stream exists. Inventory can likewise log `JetStream stream HERD_INVENTORY could not be created or updated (<class>); ...` (OPS-NATS-19): it keeps its connection and needs no restart; its relay publishes as soon as the stream exists (reservations' inventory activity consumer also creates it), and until then the relay retries the oldest unpublished config-version activity event every tick and every later one waits behind it in the outbox.

### ACL, auth, or reservations was down when a scheduled config apply came due

- Before it fires a scheduled apply, inventory asks auth whether the creator's account is active, acl (which asks auth for the creator's groups) and reservations whether the creator may still configure the device, and reservations whether the job's own reservation is active. While that cannot be answered the job is not sent; it stays `pending` past its time and is tried again at later scheduler ticks (issue #2254, CFG-SCHED-11 in `docs/specs/device-configuration.md`). Its creator or an admin can cancel it meanwhile. A later scheduled apply for the same device waits behind it, also `pending` (a dry run does not), so that they are sent in order; once the earlier job fired, was skipped, or was cancelled, the later one is tried.
- Recover: bring the service back. The job fires at one of the next ticks if the answer is yes, late: `scheduled_for` on the job is when it was due and `fired_at` when it ran. If the answer is no (the grant was removed, the reservation ended, or the account is not active), it is `skipped` with that reason.
- A job still without an answer at a try `APPLY_JOB_CHECK_RETRY_SECONDS` (600 by default) or more after its first unanswered one ends `skipped` with `could not check in time whether the creator is authorized for this device`, or the same about its reservation. Schedule it again. If every scheduled apply ends this way while the services are up, check that `INTERNAL_API_TOKEN` is set and the same in inventory, acl, auth, and reservations.
- In inventory's log each unanswered try is a WARNING with `action` `apply_job_check_unanswered`, and the end of a job `apply_job_check_gave_up`; when auth is what did not answer, inventory logs at INFO `account_state_unreachable` (it could not reach auth) or `account_state_unusable` (auth's answer did not say whether the account is active; `reason` is the status or what was wrong with the body), and acl logs `user_groups_unavailable` if its own read of auth failed.
- A job `skipped` before inventory had this rule may say `creator no longer authorized for this device` or `reservation not currently active` when a service was only out at that moment. Those rows are not changed.

### Execution was slow, restarted, or unreachable during a config apply

- A scheduled apply whose answer did not arrive stays `running`. At every tick inventory asks execution how its run ended and records that, so a slow device or a dropped connection needs nothing (issue #2296, CFG-STATE-10 in `docs/specs/device-configuration.md`). Later scheduled applies of the same device wait behind it, and it cannot be cancelled meanwhile.
- While execution does not answer, such a job stays `running` for as long as that lasts, and inventory logs `execution did not say how a run ended`. Recover: bring execution back; the job is settled at the next tick.
- An execution container that was killed during a configure leaves a run that never ends. `EXECUTION_TIMEOUT_SECONDS` plus 350 seconds after its claim (380 by default) the job ends `failed` with `it is not known whether the configuration was applied`. Look at the device, then apply again if needed. HERD does not send it again by itself.
- Execution applies one configuration to a device at a time. Another one is refused with `device_configure_in_progress` until the first ends, or, when execution died during it, for at most `EXECUTION_TIMEOUT_SECONDS` plus 260 seconds (290 by default). A scheduled apply waits and is tried again; repeat an immediate one by hand.
- The clocks of the hosts that run inventory and execution must agree within 30 seconds, and those of several execution hosts with each other. The further execution's is ahead, the less of its 60 seconds a scheduled apply has to arrive in; from about 60 seconds ahead every one is refused as sent too late (inventory logs `was not started and is tried again`) and stays `pending`, with no error on the job, until the clocks are put right. When execution's is more than 30 seconds behind, a job can end `failed` with `it is not known whether the configuration was applied` while its run is still going; the device's next apply waits for that run all the same.

### Config volume is wiped

A missing `config.json` is not an error for the app services: every setting falls back to the environment, so a stack whose `.env` carries the required values keeps running, and a running service keeps the values it read at startup. What is lost:

- Values saved only through the config UI. Each service picks up the environment value for those keys at its next restart; restore the volume from a backup (see Backup and restore) to get them back.
- The login page's configured state. It shows the setup banner until `config.json` exists again. The config service writes it from the environment at its next start when every required variable is set and the access-token settings pass its check (`docker compose restart config`); otherwise go through the wrench-icon flow (same flow as initial setup).
- The config-page password file. On its next use the config service takes `CONFIG_ADMIN_PASSWORD` when it is set (`make up` and the gate stack always set one, `admin123!` by default), and otherwise generates and logs a new password.

### Main commit accidentally force-pushed

The project's repository refuses force pushes to `main` and `release/*`, and their deletion, by a branch ruleset (`docs/specs/DEVELOPMENT.md`). A fork or mirror of your own needs a rule of its own; without one, force-push the last good commit back from a clone that still has it (`git fetch origin`, then `git push --force-with-lease origin <commit>:main`).

## Useful cross-references

- [ADMIN_HANDBOOK.md](ADMIN_HANDBOOK.md) for app-level admin tasks (device groups, templates, promotions).
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for user-reported symptoms and their root causes.
- [ENV_VARS.md](ENV_VARS.md) for every env var.
- [ROLES.md](ROLES.md) for the endpoint-level permission matrix.
- [ARCHITECTURE.md](ARCHITECTURE.md) for the architecture overview.
