# Troubleshooting

Common failure modes and how to diagnose them. Organized by what the user sees. Commands that name `$POSTGRES_USER` and `$POSTGRES_DB` need both values in your shell, unless they are inside `sh -c '...'`: `docker compose` reads `.env`, your shell does not.

## Login and setup

### `make up` or `make seed` names `https://localhost`, and another machine cannot open it

`https://localhost` always means the machine the browser runs on. When HERD runs on a lab server you reached over SSH, `make up` and `make seed` say so on their last line (issue #2116): with `HERD_GATEWAY_BIND` unset or `0.0.0.0` the stack answers on every IPv4 address of that server, so open `https://<that machine's address>` from your own machine; with `HERD_GATEWAY_BIND` set to a loopback address such as `127.0.0.1` it answers on that server only, so set `HERD_GATEWAY_BIND` in `.env` to one of its addresses and run `make up` again ([FRESH_SETUP.md](../FRESH_SETUP.md) step 2). After a change of `HERD_GATEWAY_BIND`, `make certs CERT_FORCE=1` names the new address in the certificate (FRESH_SETUP.md step 3). `make gateway-url` prints the bare URL by design, for scripts.

### Login form inputs are disabled with "System requires initial configuration. Click the wrench icon to set up HERD."

`config.json` has not been written to the `herd-config` volume, so the login page is gating behind the setup flow. Two fixes:

- Put every required value in `.env` (see `.env.example`) and run `make up` (`make prod` on a production host), which recreates every container whose environment changed. `make restart` is not enough here: it runs `docker compose restart`, which restarts each container with the environment it was created with and never re-reads `.env`. The config service's first-start auto-bootstrap will write `config.json` from the env on boot, and the login form will enable. If it does not, `docker compose logs config` carries a warning beginning `Config auto-bootstrap skipped;` that names the missing var or quotes the refusal of each value some service cannot start with, such as a placeholder `AUTH_SECRET_KEY`, an `AUTH_ALGORITHM` of `RS256`, or an `AI_GENERATE_MAX_REPAIRS` of `9` (the success line is logged at INFO, which the config service does not emit). A `LOG_LEVEL` the services start with but do not use (`verbose`, which they run at `INFO`) does not stop the bootstrap, since its copy ranks below `.env`; a save on the config page refuses it, so change it there or in `.env` before the first save (OPS-CONFIG-36).
- Or click the wrench icon on the login page, log in with the config-page password (your `CONFIG_ADMIN_PASSWORD`; with none set, `admin123!` under `make up`, and under `make prod` the generated password in `docker compose logs config`, the latest if there are several; a password you chose earlier stays valid, and setting the variable later does not replace it; a generated one that was not changed stays valid under `make up` too, where `admin123!` does not replace it; [OPERATIONS.md](OPERATIONS.md#option-b-use-the-config-ui) says what to do when its log is gone), fill in required settings, and click **Save and Restart**.

See [OPERATIONS.md](OPERATIONS.md#config-service-first-run).

### The config page saves nothing: 503 "The config data directory is not writable"

The config service runs as a non-root user since issue #1326, and the `herd-config` volume was created by an earlier release whose files belong to root, or was filled from a backup. Reads keep working for every file the service can read. When it cannot read the password file, every sign-in to the page is refused with `Invalid password`; when it can read the file but has to store another password (see [OPERATIONS.md](OPERATIONS.md#option-b-use-the-config-ui)), the sign-in answers this 503. `docker compose logs config` carries one line, `config data directory /data/herd-config is not writable by uid <uid>; run: ...`, naming the command. Run it once (it is the one in [OPERATIONS.md](OPERATIONS.md#upgrade-path), with `-f docker-compose.yml` under `make prod`); no restart is needed afterward.

### Save and Restart reports `Cannot reach the restart service: <Class>`

The config service could not get an answer from the `restarter` container. Check it is up and healthy with `docker compose ps restarter` and read `docker compose logs restarter`. A stack upgraded with `make restart` instead of `make up` or `make prod` has no restarter yet (and still runs the old config image): run `make up` (`make prod` on a production host). `A restart is already in progress` means another Save and Restart is still running; wait for its result.

### Save and Restart says the connection dropped, or that the restart did not start

A browser on the Docker host itself (Linux, IPv6 on, for example the quick start at `https://localhost`) loses its requests in flight whenever a container restarts, so the restart can cut off the page's own `POST /api/config/apply`. Before issue #1433 the page then said `Failed to save or restart` although the restart went fine. The page now keeps waiting, reads the result the config service kept (`GET /api/config/apply/last`), and shows it under Restart Result as usual. Reloading the config page shows the last result too, under `Last restart, finished <date and time>` in your browser's timezone, so it is never mistaken for the result of a new click. The messages that remain:

- `The restart did not start; try Save and Restart again`: the config service holds no run from this click (or the page could not read the config service's record before sending the restart, and then sent none). Check `docker compose ps` before trying again: another restart may still be running, or the config service itself may have been replaced while a restart ran, which forgets its record.
- `The connection dropped during the restart and no result arrived in time; check service health`: no result within about 12 minutes. Check `docker compose ps` and `docker compose logs config restarter`.
- `The connection dropped during the restart and its result could not be read; check service health` (or, after a reload, `The restart that was running did not report a result; check service health`): the config service refused the read. The usual cause is that the config session expired during the wait: a config session lasts 30 minutes from sign-in, so one that began long before the click can end while the page waits. Sign in to the config page again: the result is still there and shows under `Last restart, finished ...`. Then check `docker compose ps`.

### Sign-in says `Too many sign-in attempts`, or a script gets `429 Too many attempts; try again later`

Auth counts every password attempt, successful or not, against the source address it
comes from: a login in any mode, and a registration without an admin's access token
(IAM-LOGIN-7). Each address may make `AUTH_LOGIN_MAX_ATTEMPTS` attempts at once (default
60), refilling evenly over `AUTH_LOGIN_WINDOW_SECONDS` (default 60, so one a second).
Past that the answer is HTTP 429 with a `Retry-After` header in seconds, before the
password is checked, and the login page shows `Too many sign-in attempts. Try again in N
seconds.` The limit is per address, never per account, so it does not mean the account
is locked and it says nothing about the password: wait the stated seconds and sign in
again. Everyone behind one NAT, VPN, or proxy shares one address and one allowance;
`docker compose logs auth` shows one WARNING with action `auth_login_limited` and the
address when an address starts being refused. If that address is a whole office,
raise the two settings in `.env` and recreate auth (`docker compose up -d auth`); if it
is one client, look for a script or a client stuck retrying. A test or seed script that
signs in or registers in a burst meets the same limit from the test host: reuse one
token, space the logins, or register through an admin's token as `make seed` does.
Restarting auth clears every count.

A `503 Too many password checks in progress; try again shortly` (the login page:
`Could not reach HERD. Try again in a moment.`) is different: auth's bcrypt threads
were all busy for 5 seconds (IAM-HASH-7). See the auth entry under Scaling and sizing
in [OPERATIONS.md](OPERATIONS.md#scaling-and-sizing).

### The config page says `Too many failed login attempts`

The config login limits failed attempts. A waiting login is answered HTTP 429 `Too many
failed login attempts; try again later` with a `Retry-After` header, before the password
is checked. The page shows it as `Too many failed login attempts; try again in N seconds`
and keeps **Sign in** disabled for those N seconds; a wrong password still shows `Invalid
config password`. From a source address's third
consecutive failure, that source waits 1 second, doubling to 60 seconds; once
`CONFIG_LOGIN_MAX_ATTEMPTS` failures (default 20) from any sources fall within
`CONFIG_LOGIN_LOCKOUT_SECONDS` (default 300), every login waits that long. `docker compose
logs config` shows one WARNING line starting `config_login_locked` per wait, with the scope
and source address. Wait it out and log in once, or restart the config service (`docker
compose restart config`), which clears the counts. See
[OPERATIONS.md](OPERATIONS.md#option-b-use-the-config-ui).

### A config save answers `422 Unknown settings: <keys>`

The config page saves only the settings its schema lists, and a save that names any other
key is refused whole, with nothing written. The editor never sends such a key itself (it
shows only schema keys), so this comes from a script or a hand-built request. Settings
outside the schema, such as `SECRETS_KEK` or a `*_SERVICE_URL`, belong in `.env` or the
compose environment. See [ENV_VARS.md](ENV_VARS.md#config-service).

### The config page refuses a key in config.json

The page shows `Could not load the saved configuration.` followed by one or more reasons,
joined by `; `, and no form; a save refused for the same reason shows the same reasons
above the Save buttons. Each reason names a key placed in `config.json` by hand that the
config service refuses by name, whatever its value, and ends with `remove <key> from
/data/herd-config/config.json by hand`. The services read each key of the file into the
setting of its lower-cased name, so such a key can decide what they run with while the
page neither shows nor checks it. Each reason is one of these, word for word apart from
the key and the setting:

- `<SETTING> is also in config.json as <key>, a second spelling the config service refuses; remove <key> from /data/herd-config/config.json by hand`: a second spelling of a setting the page edits, the same name in another case (`auth_method` beside `AUTH_METHOD`) or, in any case, the name the services rename the setting to (`SECRET_KEY` for `AUTH_SECRET_KEY`). The last key of a name wins, so it can be what a service runs with in place of the value the page would show. The few second spellings no service reads (a case variant of `AUTH_SECRET_KEY` and of the other three renamed settings) are refused too, so the file keeps one spelling of each setting (OPS-CONFIG-35 in [specs/operations-and-observability.md](specs/operations-and-observability.md)).
- `DATABASE_URL is in config.json as <key>, which the config service refuses: the database connection is set in .env only; remove <key> from /data/herd-config/config.json by hand`: a `database_url` key in any case. The services would read it in place of the `DATABASE_URL` compose builds from `.env` (OPS-CONFIG-37).
- `<key> is in config.json, which the config service refuses: the services read it as their <setting> setting, which the config page does not offer; remove <key> from /data/herd-config/config.json by hand`: any other key whose lower-cased name is a setting a service reads, such as `DB_POOL_SIZE`, `SECRETS_KEK`, or `SECRETS_SERVICE_URL` (OPS-CONFIG-38). A key that names no setting, such as `POSTGRES_USER`, is not refused.

Before you remove a key that names a setting, decide where that setting's value comes
from next. The services may be running with the file's value; once the key is gone and
they restart, they run with their environment's value, or the setting's default where the
environment has none. If you rely on the file's value (for example `SECRETS_KEK`, or a
tuned `DB_POOL_SIZE`), put it in the environment first. `.env` reaches a service only
where `docker-compose.yml` passes the variable to it through a `${NAME}` line
([ENV_VARS.md](ENV_VARS.md) lists each setting). `DB_SCHEMA` and every `*_SERVICE_URL`
have no such line: `docker-compose.yml` sets some of them as fixed text and leaves the
rest at their defaults, so `.env` cannot change them, and removing such a key hands the
setting back to compose's value or the default. Then remove the key with the command
below.

The file is on the `herd-config` volume: `/data/herd-config/config.json` in the config
container, the path the message names, and read-only at `/etc/herd/config.json` in the
services that read it. The config image has Python and no editor. From the HERD
checkout, this removes one named key and writes the file back with its other keys, in
their order, in the format a save writes:

```bash
docker compose exec config python -c 'import json, pathlib, sys; p = pathlib.Path("/data/herd-config/config.json"); d = json.loads(p.read_text(encoding="utf-8")); k = sys.argv[1]; print(("removed " if k in d else "not present: ") + k); d.pop(k, None); p.write_text(json.dumps(d, indent=2), encoding="utf-8")' auth_method
```

Put the key the message names in place of `auth_method`, exactly as written: case
matters. The command prints `removed <key>`, or `not present: <key>` when the file has
no such key, in which case the keys stay as they were. Then click **Retry** on the page:
the config service reads `config.json` on every request, so the page loads without a
restart once no refused key is left. The page shows at most the first 1000 characters
of the reasons, so when the file holds many refused keys it names only the first
several. This lists every one, a line each, or prints `none`:

```bash
docker compose exec config python -c 'from app.config_store import load_config, refused_file_keys; print("\n".join(refused_file_keys(load_config())) or "none")'
```

The other services read `config.json` only when they start. If they started while the
file held the key, they still run with what they read then: **Save and Restart** on the
page, or `docker compose restart` of those services, has them read the file as it is
now.

### Services crash-loop on startup

Most common cause: `AUTH_SECRET_KEY` is missing, blank, or still the `.env.example` placeholder, and each service exits at startup with `AUTH_SECRET_KEY is unset, blank, or still a placeholder; set it in .env, or in the config UI if a configuration was saved there, to a random value, for example the output of openssl rand -hex 32`. Put a real value (`openssl rand -hex 32`) in `.env`, or complete the config-service setup. If a configuration was ever saved in the config UI (`config.json` with no `config.bootstrapped` marker beside it), that file outranks `.env`, so fixing `.env` alone does not help: enter the new value in the config UI and save, which refuses a blank or placeholder value. A value shaped like a key (anything containing `-----BEGIN `, so a public key, certificate, or even a lone BEGIN line from a multi-line paste; an `ssh-` or `ecdsa-sha2-` key; or a JSON Web Key, a JSON value with a `kty` member) stops the services with `AUTH_SECRET_KEY cannot be used as an HMAC secret; set it in .env, or in the config UI if a configuration was saved there, to a random value, for example the output of openssl rand -hex 32`; replace it the same way. A service process started outside compose with no `SECRET_KEY` at all reports `secret_key Field required` instead. An `AUTH_ALGORITHM` other than `HS256`, `HS384`, or `HS512` stops the services the same way, with `AUTH_ALGORITHM must be one of HS256, HS384, HS512`.

Second most common: config service started but `config.json` was never written. Same fix as above.

Check with `make logs` or `docker compose logs <service>`; the startup error message names the missing setting.

### `make up` refuses: `infra/postgres/init.sql is not readable by the postgres container`

`make up`, `make dev`, `make prod`, `make stack-up`, and the gates (`make master`, `make everything`) check the init file compose mounts into the Postgres container before anything starts (issue #2117), and refuse with:

```
Refusing to start: infra/postgres/init.sql is not readable by the postgres container (mode -rw-------).
  The checkout was made under a umask that takes read access away from other users (077 or 027, for example), so the service images built from it cannot read their own code either: fix the whole checkout, not this file.
  Clone again under umask 022, or run this in the checkout's top directory, then run make up again, which rebuilds the images:
    git ls-files -z | xargs -0 chmod a+rX; git ls-tree -r -d -z --name-only HEAD | xargs -0 chmod a+rx
  It makes every tracked file readable and every directory of the checked-out commit below the top one readable and searchable; it changes nothing untracked, so .env and the TLS key keep their modes. A checkout made under such a umask is not expected to work beyond that.
  A database volume an earlier start created while the file was unreadable has no service schemas and stays unhealthy; see 'Postgres is unhealthy: a schema init.sql creates is missing' in docs/TROUBLESHOOTING.md.
```

The checkout was made under a umask that takes read access away from other users (`077` or `027`, for example): git wrote every tracked file at `600` or `640` and every directory at `700` or `750`, so no user but the owner (and, at `027`, the owner's group) can read them. The Postgres container reads init.sql as a user of its own, and every service image copies its code from the checkout with those modes and then runs as a non-root user. So `chmod a+r infra/postgres/init.sql` alone gets past this check, and then every service stops at start with `PermissionError: [Errno 13] Permission denied` on its own code. Fix the whole checkout instead, either way:

- clone again under umask 022: `(umask 022; git clone <repo-url> HERD)`, then copy `.env` across;
- or run the command the message prints, in the checkout's top directory. Its first half makes every file `git ls-files` lists readable (and an executable one executable) by other users; its second half makes every directory of the checked-out commit (`git ls-tree -r -d HEAD`) readable and searchable. It changes nothing untracked: `.env` and `infra/traefik/certs/server.key`, which HERD writes at mode `600`, keep that mode, and so do a folder of your own, `node_modules/`, the top directory, and `.git`. The halves are joined by `;`, so when a tracked file is missing from the working tree, chmod reports it and the directories are still opened.

Then run `make up`, which rebuilds the images; a changed file mode invalidates the build cache, so the new images carry the readable files. A checkout made under such a umask is not expected to work beyond that; issue #2122 tracks making it work without this step. The check itself wants init.sql readable by other users (mode `644`, or any mode with the other-read bit); a file at `640` is refused too. If this checkout's stack was started before the check existed, or with a plain `docker compose up`, its database volume may already be missing its schemas: see the next entry.

### Postgres is unhealthy: a schema init.sql creates is missing

`make up` fails with compose reporting the `postgres` container `is unhealthy`. The container's health log says why: `docker inspect --format '{{json .State.Health.Log}}' <project>-postgres-1`. The check runs every 10 seconds and reports unhealthy after five failures in a row; each failure prints one of three lines (issue #2117, OPS-SCHEMA-17):

- `postgres is not accepting connections yet (see docs/TROUBLESHOOTING.md)`: the server does not answer. It is still starting (a first start on an empty volume runs init.sql first) or it keeps restarting; read `docker compose logs postgres`.
- `postgres accepts connections, but psql could not log in as POSTGRES_USER over the local socket, or the query failed (see docs/TROUBLESHOOTING.md)`, after psql's own error: the check logs in over the container's local socket without a password, which the image allows by default (`trust`). HERD's compose files keep that default. A `docker-compose.yml` changed to pass `POSTGRES_INITDB_ARGS=--auth-local=...` or to mount its own `pg_hba.conf` turns it off, and Postgres then stays unhealthy for good, with psql's `fe_sendauth: no password supplied` before this line; undo that change. The same line follows psql's `FATAL:  role "<name>" does not exist` or `FATAL:  database "<name>" does not exist` when `POSTGRES_USER` or `POSTGRES_DB` in `.env` was changed after the volume's first start: the image creates that user and database only on an empty volume, so put the old values back.
- `a schema infra/postgres/init.sql has created since v0.1.0 is missing from this database (see docs/TROUBLESHOOTING.md)`: the server answers, and one of the eleven schemas every release from v0.1.0 on creates is missing, so init.sql did not run to its end on this volume. The usual cause is an init script that failed on the first start of an empty volume: `docker compose logs postgres` shows `psql: error: /docker-entrypoint-initdb.d/init.sql: Permission denied` (the file was not readable, previous entry) or another error, then `Skipping initialization` from the restart. A volume from before v0.1.0 (nine schemas, without `integration` and `secrets`) or a schema dropped by hand gives the same line. A schema added by a release after 0.9.0 never does: the check asks only for the eleven, and a newer service creates its own schema when it starts.

For the third line, repair the volume in place, which keeps every row it holds. The image runs init.sql only on an empty volume, so fixing the file alone does not help. Make the checkout readable first (previous entry), then run init.sql by hand in the running container (an unhealthy container keeps running, so `exec` works), as the container's own user and database, the ones init.sql runs as on a fresh volume:

```bash
docker compose exec postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-${POSTGRES_USER:-postgres}}" -f /docker-entrypoint-initdb.d/init.sql'
```

Add `-p <project>` after `docker compose` for a stack other than this checkout's dev stack. Every statement in the file is safe to run again on a volume that holds data: eleven `CREATE SCHEMA IF NOT EXISTS`, each of which skips a schema that exists (psql prints `already exists, skipping`), and one `ALTER DATABASE ... SET search_path`, which sets the database's default search path to the list a fresh volume gets, replacing any value set by hand. Nothing is dropped or rewritten. The next check, within 10 seconds, reports the container healthy; then run `make up` again. Do not use `docker compose down -v` for this: it deletes the stack's volumes, its database included.

### A service exits at startup naming config.json

The log of every service but config ends with `herd_common.config_loader.ConfigFileUnusable: HERD config file /etc/herd/config.json is unusable (<reason>). It is not the first-boot copy of the environment (no config.bootstrapped beside it), so it holds the operator's own settings, and this service will not start on environment values in their place.` followed by the remedy. `<reason>` is an exception class (`JSONDecodeError`, `UnicodeDecodeError`, `RecursionError`, `ValueError`, `PermissionError`, `FileNotFoundError` for a dangling link, `OSError` for a looping one), `not a JSON object: <type>`, or `not a regular file: <kind>`. The file was saved through the config page (or predates the bootstrap marker, or was edited by hand) and has since become unreadable or stopped being a JSON object; the services refuse to fall back to `.env` because its values may differ from the saved ones, an `AUTH_METHOD` of `ldap` or `oidc` included, whose fallback `local` opens registration (issue #1451, OPS-SET-4).

Under `make prod` each service crash-loops (`docker compose ps` shows `Restarting`); under `make up` the dev reloader keeps the container up with the error in its log and the healthcheck failing. Either way `docker compose logs <svc>` shows the line above on every attempt. The config service is not affected and still serves its page. Fix it one of three ways:

- Save the settings again on the config page (it shows the environment's values for any key the unusable file held, so re-enter the ones you had saved), then Save and Restart. A save cannot replace a directory or a FIFO at that path: remove it first.
- Repair the file on the `herd-config` volume (it must be one JSON object), then `docker compose restart` the services.
- Remove it to run on `.env` alone: `docker compose exec config rm /data/herd-config/config.json`, then restart the config service (it writes a fresh bootstrap copy with the marker when `.env` holds every required key) and the others.

A file with `config.bootstrapped` beside it never stops a service this way: it is a copy of the environment, so it is ignored with one WARNING and the environment applies.

### A service exits at startup with `column <table>.<name> does not exist`

Since issue #1349 this happens only with `DB_MIGRATE_ON_START=false`: each service otherwise upgrades its schema before anything at startup reads it. The stack was upgraded in place and the new release added a column that a startup read names, before `make migrate` ran (the schema is stamped at the previous release, so startup never runs `create_all`; see [OPERATIONS.md](OPERATIONS.md#upgrade-path)). The log ends with `Application startup failed. Exiting.`, the service's healthcheck never passes, and `make up` reports `dependency failed to start: container <project>-<svc>-1 is unhealthy`. Run the service's migration, then restart it:

- Under `make up`: `make migrate-<svc>`, then `docker compose restart <svc>`. The dev reloader keeps the crashed container running, so the exec works.
- Under `make prod`: the container crash-loops and `docker compose exec` races the restarts, so use a one-off container: `docker compose -f docker-compose.yml run --rm <svc> alembic upgrade head`, then `docker compose -f docker-compose.yml restart <svc>`.

Since issue #1261 auth's own startup seed reads only ids, so `column users.<name> does not exist` from the superadmin or "Not Grouped" seed no longer happens; the remedy above still applies to any other startup read.

### A service does not start: `upgrading schema ... failed with <class>`

The service's log carries `Service '<svc>': upgrading schema '<schema>' from revision <old> to <head> failed with <class>; the schema is still at revision <old>. The service does not start. ...` and then uvicorn's `Application startup failed. Exiting.` (issue #1349). On start the service ran its new release's migrations (`alembic upgrade head`) and one of them failed. The whole upgrade runs in one transaction, so the schema is still at `<old>` with nothing of the new revisions kept; the line says what the schema holds afterwards. Only the exception's class is logged, never its text, since a database message can quote row values. Under `make prod` the container restarts and tries again, logging the same line each time; under `make up` it stays up with its healthcheck failing; the services that wait on it do not start either way.

To see the database's own message, run the upgrade by hand in a one-off container, which prints it to your terminal and nowhere else: `docker compose -f docker-compose.yml run --rm <svc> alembic upgrade head` (drop `-f docker-compose.yml` on a dev stack). Fix the cause (usually rows a new constraint or `NOT NULL` refuses), then `docker compose restart <svc>`. To bring the service up without the upgrade meanwhile, set `DB_MIGRATE_ON_START=false` for that one service, in a compose file of your own rather than `.env`, which sets it for all eleven ([OPERATIONS.md](OPERATIONS.md#upgrade-path) says how); it then starts on the old schema with a warning, which is what the release before it expects, not this one.

### A service does not start: `is stamped at revision ..., which is not in this build's migration chain`

The schema was migrated by a newer release than the image now running, typically an image rolled back after an upgrade (issue #1349). The service refuses to start on it rather than run code older than its schema, and migrates nothing down. Either start the newer release again, or downgrade the schema with the newer image first (`docker compose -f docker-compose.yml run --rm <svc> alembic downgrade <revision>`, with `<revision>` this build's head, which the line names), then start the older one. `DB_MIGRATE_ON_START=false` starts it on the newer schema anyway, with a warning, as before #1349; in `.env` it applies to all eleven services, and for this one service alone it goes in a compose file of your own ([OPERATIONS.md](OPERATIONS.md#upgrade-path) says how). A dev stack whose volume was last started from a branch with a migration that main does not have shows the same line on main; recreating the dev volume (`docker compose down -v`, discarding its data) or the same downgrade from that branch fixes it.

The line `... and this build's migration chain at <path> could not be read (<class>), so the service cannot tell whether the schema is at its head` means the image has no readable `migrations/` directory; rebuild it.

### No superadmin account after the first boot

Auth creates the superadmin from `SUPERADMIN_EMAIL`, `SUPERADMIN_USERNAME`, and `SUPERADMIN_PASSWORD` at startup, only while no superadmin exists (IAM-BOOT-1). Read `docker compose logs auth` for one of five causes:

- `SUPERADMIN_EMAIL breaks a registration email rule: <rule>. The superadmin account was not created; set a value that registration accepts and recreate auth.` (one ERROR, issue #1400; the JSON line's `reason` is the code). The email is held to the rules `POST /register` applies, with one exception: an ASCII address on a reserved or dotless domain such as `admin@corp.local`, `admin@lab.test`, or `admin@localhost`, which registration refuses, is accepted when its domain is made of plain host-name labels (see [ENV_VARS.md](ENV_VARS.md)). `<rule>` is `Email must be a valid email address` (`reason` `not_an_email`: the value is not one address with one `@`, its part before the `@` is quoted or has a doubled or leading dot, its domain is an IP address or ends with a dot or has an `xn--` label, or it holds white space, a control, or an invisible character, or its domain is reserved or has no dot and the value is not a plain ASCII address the fallback takes (a character outside ASCII, a display name, a part before the `@` over 242 characters, a dotless name that does not end in a letter, a domain label with a character other than a letter, digit, or hyphen)) or `Email must contain only ASCII characters` (`reason` `not_ascii`: a character that is still outside ASCII once registration has normalized the address (before or after the `@`), or an internationalized domain in either its Unicode or its `xn--` form); `Email must be one registration accepts` appears only if registration gains a rule this list does not know. The value itself is never logged. Set an ASCII address such as `admin@example.com` or `admin@corp.local` and recreate auth as for the password below. If the password is refused too, its ERROR follows on the same boot.

- `SUPERADMIN_PASSWORD breaks a registration password rule: <rule>. The superadmin account was not created; set a value that registration accepts and recreate auth.` (one ERROR, issue #1450). The password is held to the rules `POST /register` applies, so the value you set is one `POST /login` takes: 8 to 72 characters after surrounding white space is trimmed (characters, not bytes, so 72 accented letters are fine), with no NUL character. A value with an embedded newline is accepted too, but no browser password field can take it, so avoid one. `<rule>` names the rule broken (`Password must be at least 8 characters`, `Password must be at most 72 characters`, `Password must not contain a NUL character`, or `Password must be encodable as UTF-8`; `Password must be one registration accepts` appears only if registration gains a rule this list does not know); the value itself is never logged. Set a value that fits in `.env` and recreate auth (`docker compose up -d auth`; `docker compose restart auth` keeps the old environment and logs the same ERROR); if a configuration was ever saved on the config page, set it there instead, since `config.json` outranks `.env`. Auth keeps running meanwhile, and the seed tries again at every start until the account exists.
- `SUPERADMIN_EMAIL '<email>' is already registered as a regular user. Superadmin was not created.` (a WARNING): choose another email for the superadmin. The check also matches an account holding the address as registration would store it, so `admin@EXAMPLE.com` finds an `admin@example.com` account.

If the account was created but signing in with the configured email answers `Invalid credentials`, look for the WARNING `SUPERADMIN_EMAIL was stored as registration stores it, which differs from the configured value ...`: the account holds the normalized address (the domain in lower case, a fullwidth character mapped to ASCII, a role mailbox name such as `Postmaster` in lower case, a display name dropped), and login compares emails exactly. Sign in with that form, and set `SUPERADMIN_EMAIL` to it so `make seed` and the test suites, which read the setting, sign in too.
- `The superadmin account was not created: <reason>. If another auth instance created it at the same moment, nothing needs doing; otherwise set a value no account holds and recreate auth.` (a WARNING; `reason` in the JSON line). The insert lost to a value another account holds: `SUPERADMIN_USERNAME is already held by an account` (`username_taken`: a regular account already has that username under another email), `SUPERADMIN_EMAIL is already held by an account` (`email_taken`: usually a second auth instance that started at the same moment and created the superadmin, in which case it exists and nothing needs doing), or `a value it needs is already held by an account` (`other`). Neither value is logged. Choose a username no account holds and recreate auth; auth keeps running meanwhile.
- Nothing about the seed at all: one of the three values is empty (or only white space), so the seed was skipped by design.

Once a superadmin exists the three values are never read again, so changing them later, or leaving a value the rules would refuse, has no effect and logs nothing.

### `make up` refuses to start, or the page hangs after `make up` following `make everything`

A successful `make everything` leaves its seeded gate stack (compose project `<dir>-gate`, for example `herd-public-gate`) serving `https://localhost` (or the `HERD_GATEWAY_BIND` address, issue #1256) on host ports 80 and 443. The dev stack publishes the same ports, so the two cannot run together. `make up`, `make dev`, and `make prod` therefore refuse to start while another compose project publishes host port 80 or 443, with a message such as:

```
Refusing to start compose project herd-public: another stack already publishes host port 80 or 443.
  Held by compose project herd-public-gate (started from /home/you/HERD-public).
  That is this checkout's seeded gate stack: a successful 'make everything'
  left it serving https://localhost, built from this checkout. Either
    - use it as is at https://localhost (this address works on this machine only; from another machine open https://<this machine's address>, and HERD_GATEWAY_BIND in .env picks the addresses HERD answers on, as .env.example explains), or
    - run 'make gate-down' (this PURGES the gate stack's database), then run 'make up'.
  Or give this stack host ports of its own: set each of HERD_GATEWAY_HTTP_PORT, HERD_GATEWAY_HTTPS_PORT, HERD_GATEWAY_DASHBOARD_PORT, POSTGRES_PORT, HERD_NATS_PORT, and HERD_NATS_MONITOR_PORT to a free port (see .env.example).
```

Remedy: use the gate stack as it is, or run `make gate-down` and then the command that was refused, which the message names (`make up` here; `make prod`, `make dev`, a gate, or `make stack-up` when that is what you ran). To run both, follow the last line: set the six settings it names in `.env`, each to a port nothing on this host uses, add the new address to `CORS_ORIGINS`, and run the same command again (`docs/ENV_VARS.md`). The check looks at the two gateway ports only, so neither it nor the line can tell you that the other ports you pick are free: `docker ps` and `ss -ltn` show what is taken. Moving only the two gateway ports gets past this check and no further when the holder is a HERD stack on the default ports: it also holds the loopback ports of the dashboard, Postgres, and NATS, which the check does not look at. A gate moved to other ports starts, and can still fail later in two phases. Its OIDC phase needs an HTTPS port of 443, 10443, 20443, 30443, 40443, or 50443, because the test lab accepts a sign-in callback on those only (`infra/oidc-test/dex.yaml`). Its browser phase starts Selenium on 4444 and 7900, which the line does not name and does not move: `make test-e2e-stop` removes this checkout's own Selenium, and for another stack's, stop that stack with its profile (`docker compose -p <project> --profile e2e down`) or set `HERD_SELENIUM_PORT` and `HERD_SELENIUM_VNC_PORT` to free ports. Stopping the holder and running the gate on the default ports avoids the first and needs no settings. For a test stack, `make stack-up` moves every port at once ([OPERATIONS.md](OPERATIONS.md#quick-reference-commands)). A refusal of `make up`, `make dev`, `make prod`, or a gate ends with that line whoever holds the ports; a refusal of `make stack-up`, which sets every port from `STACK_PORT_BASE`, ends by asking for another base instead. `make gate-down` deletes the gate stack's volumes, so its seeded data is gone; the dev stack's own data is untouched. When the holder is another checkout's gate stack, the message gives the exact `docker compose -p <project> --profile e2e down -v --remove-orphans` teardown instead, since this checkout's `make gate-down` would not touch it; any other project is named with a `docker compose -p <project> down` hint. The guard compares against the project name `docker compose config` reports for the checkout, so a running dev stack of your own never blocks `make up`; when compose cannot render the configuration the guard refuses with `Could not determine this checkout's compose project name`. `make everything` and `make master` run the same check before they start the gate stack (their remedies name the gate that was run, such as `make master`, not `make up`), so a gate run never sends its tests into another checkout's serving stack. When the dev project has no containers, `make logs` follows the one HERD stack that holds the gateway ports (a compose project whose `traefik` service holds them: the gate stack, typically) after a line naming it, and when nothing, more than one holder, or a holder that is not a HERD stack holds them it follows nothing, lists each holder with the command that follows its logs, and exits non-zero (issue #1745); those lines go to stderr. The URL in these messages is the one this checkout's Makefile derives from `HERD_GATEWAY_BIND` (`make gateway-url`); for another checkout's stack, which may bind another address, it is a best guess. The guard judges by host port only, so it also refuses when the two stacks are bound to different addresses.

Before this guard, starting anyway produced two failures. The dev Traefik could not bind the ports and stayed `Created`, and the dev `postgres` and `nats` could come up with no network attached, so every service died with `socket.gaierror: Temporary failure in name resolution` (`dependency ... is unhealthy` from compose). Worse, the gate stack's own Traefik read the dev stack's containers over the shared Docker socket, because both stacks carry the same `traefik.*` labels, and load-balanced each route across both stacks' containers; the dev ones sit on a network the gate Traefik cannot reach, so about half of the requests to `/` and `/api/config/status` hung and the page never finished loading. Each stack's Traefik now admits only containers of its own compose project (a `--providers.docker.constraints` rule on the `com.docker.compose.project` label in `docker-compose.yml`), so a second project on the host can no longer change what a running stack serves. If you still see a route with servers from two stacks (`curl -s http://127.0.0.1:8080/api/http/services` lists more than one server for `config@docker`), that Traefik predates the fix: recreate it with `docker compose -p <project> up -d --no-deps --force-recreate traefik`. Recreate, never restart, a Traefik from before the fix: restarting it fails with a `not a directory` mount error and leaves a root-owned `infra/traefik/traefik.yml` directory behind (see the upgrade note in `docs/OPERATIONS.md`; remove it with `sudo rmdir infra/traefik/traefik.yml`).

### Every path answers Traefik's `404 page not found`, or the stack waits on `socket-proxy`

Traefik builds its routes from container labels, which it reads through the `socket-proxy` container (issue #1424), and it starts only once that proxy's health check passes. So:

- Traefik, which waits for the proxy's health check, does not start, and nothing answers on 443: the proxy cannot reach the Docker socket. The proxy tries the socket once at start and, when it cannot connect, logs `socket not available` and exits with code 2; its restart policy starts it again, so `docker compose ps -a socket-proxy` shows it exited or restarting with code 2, not merely unhealthy. It mounts the host's `/var/run/docker.sock` and opens it as uid 0 with no capabilities. Rootless Docker is not supported: its daemon's socket is not at `/var/run/docker.sock` (it is under `/run/user/<uid>/`), so the mount does not reach that daemon. A daemon with user namespace remapping is not supported either: uid 0 in the container is then an unprivileged uid on the host, which cannot open the root-owned socket. `docker compose logs socket-proxy` names the socket error.
- Every path, the page included, answers `404 page not found` in plain text: Traefik is up but has no routes from Docker. `docker compose logs traefik` shows `providerName=docker` errors, and `docker compose logs socket-proxy` shows each refused request as a `blocked request` warning with its method, path, and reason (`forbidden IP`, `method not allowed`, or `path not allowed`). One `HEAD /_ping` refusal per Traefik connect is normal (its Docker client retries the ping as a GET). A `path not allowed` for another path means the running Traefik asks for a request discovery did not need before, for example after a Traefik upgrade; the proxy's allowlist is the `-allowGET` flag in `docker-compose.yml`, pinned by `tests/unit/test_socket_proxy_guard.py` (OPS-GUARD-14), and widening it is a design change (ADR 0017, addendum). A `forbidden IP` means the request did not come from the address `traefik` resolves to on `herd-sock`.

Recreate, not restart, after fixing the cause: `docker compose up -d` (add `-f docker-compose.yml` under `make prod`, `-p <dir>-gate` for a gate stack).

### The browser warns about the certificate at the `HERD_GATEWAY_BIND` address, or `https://localhost` is refused

With `HERD_GATEWAY_BIND` set in `.env` (issue #1256), Traefik publishes ports 80 and 443 on that one address, so `https://localhost` and every other interface answer `connection refused`, by design; browse to `https://<that address>` (`make gateway-url` prints it). A browser there warns about the certificate until you trust it by hand (FRESH_SETUP.md step 3): `make certs` generates a self-signed certificate that names the address, but only when the checkout has no key yet, so after setting or changing `HERD_GATEWAY_BIND` on a checkout that already has one run `make certs CERT_FORCE=1` and recreate Traefik (`docker compose up -d --no-deps --force-recreate traefik`). The host-side harnesses (seed, integration, contract, e2e, load) skip certificate verification, so they are unaffected. To serve on every interface again, remove the line (or set `0.0.0.0`) and run `make up`, which recreates Traefik with the new ports.

### Every HTTPS request fails during the TLS handshake, and Traefik logs `Error while creating certificate store`

The gateway answers no TLS handshake at all: the browser reports the connection was closed or reset, `curl -k` fails with `SSL_ERROR_SYSCALL` or `unexpected eof`, `openssl s_client -connect <address>:443` prints `no peer certificate available`, and `make _master-wait-healthy` times out although every container is healthy. Traefik's log has `Unable to parse certificate /etc/traefik/certs/server-chain.crt` followed by `Error while creating certificate store ... tlsStoreName=default`. Traefik could not load the pair `infra/traefik/dynamic.yml` names (`server-chain.crt` and `server.key` under `infra/traefik/certs/`: missing, empty, or not matching), and because that pair is also the default store's certificate (issue #1239), it has no certificate to offer any client; it does NOT fall back to its built-in `TRAEFIK DEFAULT CERT`. The usual cause is a stack started with a bare `docker compose up` on a checkout where `make certs` never ran: only `make up`, `make dev`, `make prod`, and the gates run it, and the CI and nightly workflows run it as a step of their own before their `make _ci-stack-up`, which runs `docker compose up -d`.

Remedy: run `make certs`, then recreate Traefik so it loads the files: `docker compose up -d --no-deps --force-recreate traefik`. If the key exists but does not match the certificate (Traefik logs `private key does not match public key`), run `make certs CERT_FORCE=1` instead, then recreate Traefik and trust the new certificate on your clients (FRESH_SETUP.md step 3). If `make certs` fails with `Permission denied`, Docker created `infra/traefik/certs` as root before the checkout had it: `sudo chown -R "$(id -u):$(id -g)" infra/traefik/certs` and run it again. A page that shows `TRAEFIK DEFAULT CERT` instead means a Traefik still running the `dynamic.yml` from before #1239; recreate it the same way.

### Every path answers 404 after an edit to `infra/traefik/dynamic.yml`

The Traefik command attaches the `security-headers@file` middleware to the HTTPS entry point (issue #1332, OPS-GUARD-15), and that middleware is defined in `infra/traefik/dynamic.yml`. When Traefik starts (or is recreated) with a `dynamic.yml` it cannot load (a YAML error, say), nothing from the file is loaded, `security-headers@file` included, so every router on the entry point names a middleware that does not exist and is left in error: no router serves, and Traefik answers every path, `/` included, with its own 404. The file also holds the certificate settings, so the gateway falls back to its default certificate too.

Remedy: fix the file, check it with `uv run --frozen pytest tests/unit/test_gateway_security_headers.py`, which reads it as YAML and pins every value in it, then recreate Traefik (`docker compose up -d --no-deps --force-recreate traefik`): the file is a single-file bind mount, so a fix that replaces it (a git checkout, or an editor that saves by renaming) does not reach the running container. `curl -s http://127.0.0.1:8080/api/http/routers` (the loopback-only dashboard port) lists each router with its status.

### A large or slow upload fails after 60 seconds

Symptom: a request that sends a large body (an upload over a slow link, a script that streams its body) ends after about 60 seconds, while the client is still sending, in a `504 Gateway Timeout` or a `499` from the gateway, and the service behind it receives a body that stops short. Traefik v3 reads a whole request, body included, under a `readTimeout` of 60 seconds by default, and the gateway before issue #2040 did not set it. A slow ANSWER is not cut: a request that arrives in full and then waits minutes for its response is not affected (answers of 130 and 320 seconds were measured, over HTTP/1.1 and HTTP/2).

Since issue #2040 the Traefik command in `docker-compose.yml` sets `--entryPoints.websecure.transport.respondingTimeouts.readTimeout=300s` (OPS-GUARD-20), so a body has 300 seconds to arrive: the largest body a route takes at its defaults, 26,476,544 bytes, needs a link of 706 kbit/s or faster. A body still arriving after 300 seconds is cut the same way; the value is finite on purpose, so a slow client cannot hold a request read open for ever.

Remedy: a Traefik container created before the flag keeps the old value, because Traefik reads its command line only at start and a restart reuses the container's old command. Recreate it, never restart it: `docker compose up -d --no-deps --force-recreate traefik`. To check, `docker inspect <traefik container> --format '{{json .Config.Cmd}}'` lists the flag when the container has it.

### Login succeeds but every API call returns 401

Either:
- The `AUTH_SECRET_KEY` changed after tokens were issued. Access tokens signed with the old key are refused everywhere, but refresh tokens do not depend on the key, so the client's silent refresh normally recovers on its own; a user needs to log in again only when the refresh fails too. See [SECURITY.md](../SECURITY.md) for ending sessions after a rotation.
- Clock skew between the auth service (which signs the token) and another backend service (which verifies it) is more than 10 seconds: every service accepts a token up to 10 seconds past its expiry and refuses one issued more than 10 seconds in its future.
- The bearer token expired (30 min default). The auth client refreshes it automatically, and every open tab shares the refreshed session (issue #1316); when the refresh itself is refused, the client signs the user out and the sign-in page returns them, with the same account, to the page that needed it.

### A request answers `413` with `body_too_large`

The body was larger than the route accepts (issues #1466, #1484): `{"detail": [{"type": "body_too_large", "loc": ["body"], "msg": "Request body is larger than <limit> bytes"}]}`. Every service, config included, refuses a body over `MAX_REQUEST_BODY_BYTES` (256 KiB by default; 4 MiB before #1484) before it parses it or checks the caller's token, so a client gets this 413 even without credentials. Each refusal logs one INFO line in the service that refused it, with `action` `request_body_too_large`, the limit, and `declared` (the `Content-Length` said so) or `received` (the bytes passed the limit); the log never holds any of the body. The service keeps the connection open and discards the rest of the body, so the client sees the 413 even while it is still sending, and its next request can use the same connection.

- A route that takes a large JSON body (a topology or template canvas save, a reservation's fork canvas or fork save, an AI commit, a device configuration version, a bulk connection create, and the execution and cabling routes those are forwarded to) accepts the default plus 4 MiB, so the number in the message is larger; that holds a canvas of about 1,880 devices with four links each, as the editor saves it. Raise `MAX_REQUEST_BODY_BYTES` in `.env` and recreate every service (`make up`, or `docker compose up -d` for each): every marked route rises by as much, and since a canvas passes through reservations and cabling, the smallest limit on the path wins.
- Any other route (a device or template create, a secret, preferences, and every route a caller reaches without a token): its limit is the default. A client that sent more than 256 KiB to such a route before #1484 now gets this 413; raise `MAX_REQUEST_BODY_BYTES` on every service together if the body is legitimate, and report the route, since a route that legitimately takes more belongs in the large-JSON table. An operator who set `MAX_REQUEST_BODY_BYTES=4194304` explicitly keeps 4 MiB on every route, gaining nothing, and the large-JSON routes then take 8 MiB and the routes they forward to 8.25 MiB; remove an explicit 4194304 to take the new default.
- A body near a route's bound, sent pretty-printed: the bounds are measured as compact JSON. A `POST /pathfind/batch` of its 2,000 pairs is 236011 bytes compact but 288019 indented by two spaces, over the default; send compact JSON (what `JSON.stringify` and httpx write).
- An upload (a driver package, a bulk import file, AI generate files, the package validator): its limit is the default plus the files the route accepts, so the number in the message is larger. Raise the route's own setting (`DRIVER_MAX_SIZE_BYTES`, `UPLOAD_MAX_FILES` and `UPLOAD_MAX_FILE_BYTES`, `VALIDATE_PACKAGE_MAX_BYTES`); the bulk imports' 10 MiB file bound is fixed in code. The table is in [docs/specs/operations-and-observability.md](specs/operations-and-observability.md) (OPS-VALID-10).

### One local account always gets `Invalid credentials` after an upgrade (bcrypt cost above 14)

Since issue #1425 the auth service refuses a stored password hash whose bcrypt cost is above 14 without checking it (a cost-31 check held the service for about 31 hours). HERD itself writes only cost 12, so such a row exists only after a direct database write or an import of hashes made elsewhere. That account's every password login answers 401 `Invalid credentials`, exactly like a wrong password, and `docker compose logs auth` shows the WARNING `Stored password hash is not a usable bcrypt hash` on each attempt (it names neither the account nor the hash).

Find the rows the ceiling refuses (the pattern is the auth service's own usable-hash shape at costs 15 to 31):

```bash
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" <<'SQL'
SELECT id, email, auth_source, split_part(hashed_password, '$', 3) AS cost
  FROM auth.users
 WHERE hashed_password ~ '^\$(2|2a|2b|2y)\$(1[5-9]|2[0-9]|3[01])\$[./A-Za-z0-9]{53}$';
SQL
```

Remedy: reset each listed account's password. HERD has no reset route, so write a new cost-12 hash directly. Generate it inside the auth container (the prompt does not echo, and the password stays out of your shell history), then store it and give the user the new password:

```bash
docker compose exec auth python -c \
  "import getpass; from app.services.passwords import hash_password; print(hash_password(getpass.getpass('New password: ')))"
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -v hash='<the printed hash>' -v email='<the account email>' <<'SQL'
UPDATE auth.users SET hashed_password = :'hash' WHERE email = :'email';
SQL
```

Use a password of 8 to 72 characters with no NUL character, the rules registration applies; `hash_password` refuses one it cannot hash. The account signs in at once, with no restart.

### LDAP login fails immediately

When `AUTH_METHOD=ldap` (see [ENV_VARS.md](ENV_VARS.md#ldap--active-directory)), first look at the status of the failed `POST /api/auth/login` (the browser's network tab, or `docker compose logs auth`). Since issue #1403 the two kinds of failure answer differently, and the login page shows `Could not reach HERD. Try again in a moment.` for the first and `Invalid credentials. Check your email or login name and your password.` for the second.

A 503 `Directory unavailable, credentials not checked` on every login means HERD could not ask the directory, so no password was judged. Auth logs a WARNING `LDAP unavailable during login` (action `ldap_error`) whose message names the cause:

- Service-account bind is failing: double-check `LDAP_BIND_DN` and `LDAP_BIND_PASSWORD`. The auth service also logs `ldap_bind_failure` with the DN that refused.
- The server cannot be reached, or answers too slowly (connect timeout 10 s, receive timeout 30 s): check `LDAP_SERVER_URL`, the port, and the network path from the auth container.
- TLS handshake fails. Start with `LDAP_USE_TLS=false` and a plain `ldap://` URL against a lab server to confirm the rest of the config, then re-enable TLS once the DN / filter are known good.
- `LDAP_USER_BASE_DN` does not exist in the directory (the search answers `noSuchObject`), or the search is refused (access rights, or a referral to another server, which HERD does not follow: see "HERD reads the configured LDAP server only" below).
- The login search stopped at a directory time or administrative limit (`timeLimitExceeded`, `adminLimitExceeded` in the message), with or without an entry: an entry from a search that did not finish does not prove it is the only match (issue #1447), so nothing is signed in. Raise the directory's limit for the service account, or narrow `LDAP_USER_BASE_DN`.
- `LDAP_SERVER_URL` or `LDAP_USER_BASE_DN` is empty: auth logs the ERROR `LDAP not fully configured; login cannot be checked`.
- `LDAP_USER_FILTER` is not a usable template: auth logs the ERROR `ldap_user_filter_invalid` once at startup and at every login, with the defect in `reason` (`unknown_field` for a placeholder other than `{username}`, such as `{user}` or `{0}`; `unbalanced_brace` for a single `{` or `}`, write a literal brace as `{{` or `}}`; `no_username_field` when `{username}` is missing; `too_long` over 4096 characters; `invalid_filter` when the result is not an LDAP filter, such as an unbalanced parenthesis or `({username})`, with the class in `exception_class`; `username_outside_value` when `{username}` is an attribute or matching rule, as in `({username}=x)`; `username_negated` for `{username}` inside `(!...)`; `or_branch_without_username` for an `(|...)` with a branch that does not hold `{username}`). No directory call is made. Fix the value and restart auth.

A 401 `Invalid credentials` means the directory answered and refused this login, so it is the user's to fix:

- User not found under `LDAP_USER_BASE_DN`, or the `LDAP_USER_FILTER` does not match (e.g. the directory uses `uid=` not `sAMAccountName=`). The log line is `ldap_user_not_found`. When EVERY user gets this, the filter is the likely cause.
- More than one directory entry matches the login name (two people with the same `uid`, two accounts of one person, or a prefix under a substring filter such as `(uid={username}*)`). Every password is refused, nothing is bound as either entry, and auth logs the ERROR `ldap_user_ambiguous` with `setting` `LDAP_USER_FILTER`, the count, and the login name, never the entries (issue #1447). Find the entries with a search of your own for that name, then make the filter, or the directory, give one entry per name.
- The password is wrong, or the directory refuses the account (disabled, locked, expired). The log line is `ldap_bind_failure` with the user's DN.
- The password holds a character the LDAP client refuses before sending it (a tab, another control character, a private-use character, or mixed right-to-left and left-to-right text; RFC 4013 SASLprep). Nothing is sent to the directory; the log line is `ldap_password_refused` with the username.
- The directory entry has no `mail` attribute (or whatever `LDAP_EMAIL_ATTRIBUTE` is set to). HERD refuses to provision a user it cannot address by email; the log line is `ldap_missing_email`. When it follows `ldap_attribute_not_text` for the same DN, the attribute is there but holds no text (a value that is not UTF-8, often because the setting names a binary attribute such as `jpegPhoto` or `objectGUID`, an empty value, or a control character); point the setting at the attribute that holds the address.
- The email returned by the directory collides with an existing local account. Either delete the local row or set `AUTH_METHOD=local` temporarily.
- The account was provisioned before issue #1448 from a binary attribute value, so its email or username is the text of a bytes repr, such as `b'\xffcarol@example.com'` (see "LDAP accounts with a bytes-repr email or username" below).

### LDAP accounts with a bytes-repr email or username

Before issue #1448 a directory value that was not UTF-8 was stored as the text of its Python bytes repr. HERD no longer does that, but rows created earlier stay. Find them on PostgreSQL (checked against the `auth.users` table; on SQLite `LIKE` ignores case and also matches `B'...`):

```sql
SELECT id, username, email, is_active
FROM auth.users
WHERE auth_source = 'ldap'
  AND (email LIKE 'b''%' OR email LIKE 'b"%'
       OR username LIKE 'b''%' OR username LIKE 'b"%');
```

The pattern also matches a real address or name that happens to begin with `b'` or `b"`: inspect each row (a repr shows escapes such as `\xff`) before changing it.

- A repr email: the account can no longer sign in, because login finds the account by the directory's email, which is now either the real address (no account has it, so login provisions a new one, which is refused as a username collision while the old row holds the same username) or no text at all (the 401 above). If the person's directory entry now holds a text address, set it on the old row (`UPDATE auth.users SET email = '<address>' WHERE id = '<id>';`) so they keep their groups and role, or deactivate the old row. With the deactivation sweep on, such a row counts as absent unless a directory entry still holds an email value that is not text: then the sweep holds back the account whose username matches that entry's username (or, when the entry has no readable username either, every deactivation the disabled filter did not prove), records `email_unreadable` in the run's `sweep` detail with `held` and `held_passes`, and logs the ERROR `ldap_sync_deactivation_held`. A hold that lasts is a directory value to fix, not a state to leave: a user who can edit their own email attribute can cause one.
- No usable username: when the entry's `LDAP_USERNAME_ATTRIBUTE` holds no text and the typed login name is not usable either (longer than 100 characters, or holding a refused character), a returning user still signs in, but a first login is refused (`login_failure` with reason `missing_username`), since a new account needs a username.
- A repr username: login never updates a username, and group sync skips the member as `missing_username` while the username attribute holds no text. Once `LDAP_USERNAME_ATTRIBUTE` names a text attribute, the next sync renames the account of every mapped-group member (`ldap_sync_username_repaired`); rename any other by SQL (`UPDATE auth.users SET username = '<name>' WHERE id = '<id>';`). `full_name` started as the username and the user may change it.
- Active Directory with `LDAP_USERNAME_ATTRIBUTE` set to `objectGUID` or `objectSid` (binary): every account provisioned before the fix has a repr username, new logins now take the typed login name as the username, and group sync skips every member as `missing_username`, which also holds back every removal, so mapped groups stop changing and every run is `partial`. Set `LDAP_USERNAME_ATTRIBUTE=sAMAccountName` (the default) or `userPrincipalName`, restart auth, and run a sync to repair the usernames of mapped-group members.

### Every LDAP sync run ends `partial` with `enumeration_unavailable`, and auth logs `ldap_enumeration_page_bound`

With the deactivation sweep on (`LDAP_SYNC_DEACTIVATION_ENABLED=true`), the sweep lists every email-bearing entry under `LDAP_USER_BASE_DN` in pages of 500, at most 2,000 pages a walk (issue #2020, IAM-SWEEP-2). When the directory still has more to send after the 2,000th page, auth logs the ERROR `LDAP paged enumeration reached its page bound before the directory ended it` (action `ldap_enumeration_page_bound`, with `enumeration`, `max_pages`, and `entries_seen`, the count of entries that walk read), and the run's `sweep` detail records `enumeration_unavailable` with `present-emails enumeration did not end within 2000 pages` (or `disabled-emails`). Until that changes, every run ends `partial` and the sweep changes no account in either direction: nobody is deactivated or reactivated. Group sync is not affected.

On an honest directory this means one of two things:

- The directory pages fewer than 500 entries at a time (`entries_seen` well under 1,000,000, about 2,000 times its page size). Raise the server's per-page limit for the service account to at least 500.
- More than 1,000,000 email-bearing entries sit under `LDAP_USER_BASE_DN` (`entries_seen` near 1,000,000). Narrow `LDAP_USER_BASE_DN` to the part of the tree that holds HERD's users.

An `entries_seen` far below either (a few, or none, per page) points at a directory that keeps sending a paging cookie it never ends: a fault to take to the directory's owner.

### HERD reads the configured LDAP server only, and auth logs `ldap_referral_not_followed`

HERD reads users and groups from the server `LDAP_SERVER_URL` names only; it does not follow referrals or search references (IAM-LDAP-17). There is no setting to change that. When the server answers an operation with a referral, the answer names another server instead of giving one, and auth logs the WARNING `LDAP answer was a referral to another server, which auth does not follow` (action `ldap_referral_not_followed`, with `operation`: `search`, `paged_search`, `service_bind`, `start_tls`, or `user_bind`), without the server it named. What follows:

- Login answers the 503 `Directory unavailable, credentials not checked` for a referral to the login search, the service-account bind, or StartTLS, and the 401 `Invalid credentials` for a referral to the user's own bind.
- A sync run skips the group as `directory_unavailable` or `member_resolution_unavailable` (the skip's `error` names the operation and says it was a referral), changes nothing in it, and holds back the deactivation of its members (IAM-SWEEP-11, below); a referral to the presence listing is `enumeration_unavailable`, which changes no account.
- Creating a mapping answers 503 `Directory unavailable, mapping not validated`.

A search result reference (a pointer, inside a search's answer, to part of the tree another server holds; Active Directory sends them from a domain root) is skipped without a log line: HERD reads the entries the configured server sent. A person whose entry lies behind one is not found at login (`ldap_user_not_found`). With the deactivation sweep on, such a person's account counts as absent when no mapped group lists them. When a mapped group lists them, sync looks up their DN on the configured server; a directory that answers that lookup with a referral (Active Directory does, for a DN in another domain) makes the group unread (`member_resolution_unavailable`), so the group changes nothing and the deactivation of every LDAP member of its HERD group is held back.

What to do when your users or groups live on more than one server:

- Point `LDAP_SERVER_URL` at a server that holds the whole tree you search. In an Active Directory forest that is a Global Catalog (port 3268, or 3269 for `ldaps://`), which answers for every domain. A Global Catalog holds a partial set of each entry's attributes: check that every attribute HERD is configured to read is in it, namely `LDAP_EMAIL_ATTRIBUTE`, `LDAP_USERNAME_ATTRIBUTE`, `LDAP_GROUP_NAME_ATTRIBUTE`, `LDAP_GROUP_MEMBER_ATTRIBUTE`, and every attribute `LDAP_DISABLED_FILTER` names (`mail`, `sAMAccountName`, and `userPrincipalName` are in it as Active Directory installs it). `userAccountControl` is in it too, so a disabled filter on it, such as `(userAccountControl:1.2.840.113556.1.4.803:=2)`, works against a Global Catalog. A Global Catalog lists the members of another domain's group only for universal groups, so map universal groups when their members span domains.
- Or set `LDAP_USER_BASE_DN` to the part of the tree the configured server holds, and map only groups that server holds.

While a mapped group stays unread, the deactivation sweep holds back the deactivation of every LDAP member of its HERD group, whatever the reason the group could not be read (IAM-SWEEP-11). HERD stores no DN, so the hold covers every LDAP account in that HERD group: one an admin added by hand, and one that belongs through another mapping to the same HERD group, too. Meanwhile a member whose directory entry is gone stays active, and their API tokens keep working; of the held members, only one whose entry `LDAP_DISABLED_FILTER` matches is deactivated. The hold has no bound. Each pass that holds anyone records `group_unread` in the run's `sweep` detail, with `held` (the accounts held) and `held_passes` (the passes in a row that held), and logs the ERROR `LDAP deactivation sweep held back <n> deactivation(s): a mapped group they belong to could not be read this pass; held <k> pass(es) in a row` (action `ldap_sync_deactivation_held_group_unread`). What to do:

- Find the group in the run's `skipped_groups` detail and fix what stops it being read: the server URL as above, the network path, or the service account's access.
- Or delete the mapping when the group is not needed; the next pass then sweeps its members like any other account.
- Meanwhile, deactivate a person who has left by hand as an admin (`POST /api/auth/users/<id>/deactivate`); the sweep does not reactivate an account an admin deactivated.

### A large LDAP group is skipped as `directory_unavailable`, and auth logs `ldap_group_member_range_unread` or `ldap_group_member_range_bound`

Active Directory sends the members of a group larger than its `MaxValRange` (1,500 by default) in ranges of that many, and HERD asks for the ranges one at a time (IAM-LDAP-18). A group is used only when every range was read: when one is not, the run's `skipped_groups` detail records the group as `directory_unavailable`, the group changes nothing, the deactivation of its members is held back (`group_unread`, the entry above), and the run ends `partial`. The other groups are reconciled as usual. Which log line you see says why:

- The WARNING `LDAP group member list was not read whole; the group is skipped as unread` (action `ldap_group_member_range_unread`), with `reason` and `searches` (the number of the search that stopped the read; 1 is the group's own search), and the skip's `error` starting `group member read stopped:`. `result_code` means a range search ended in an error (the error gives its number: 51 is busy, 3 a time limit, 11 an administrative limit, 50 insufficient access): check the directory's load and limits and the service account's read access to the group; the next pass tries again. `no_entry`, `no_range`, `ambiguous_range`, `malformed_range`, and `wrong_start` mean the directory answered with something other than the next range; the next pass tries again, and when it repeats on every pass, take the `reason` to the directory's owner.
- The ERROR `LDAP group member list reached its range search bound before the directory ended it` (action `ldap_group_member_range_bound`, with `max_searches` and `values_read`), and the skip's `error` `group member read did not end within 1000 range searches`. HERD reads at most 1,000 ranges of one group: 1,500,000 members at Active Directory's default. A `values_read` near 1,000 times the range size means the group is larger than that, or the directory's `MaxValRange` is set low (at 100 a range the bound admits 100,000 members): raise `MaxValRange` in the domain controllers' LDAP policy (`ntdsutil`), or map smaller groups. A `values_read` far below that points at a directory that keeps sending ranges it never ends: a fault to take to the directory's owner.

An attribute other than the group's member attribute sent in ranges (an email attribute with more than 1,500 values, say) is not read at all: a login whose entry holds one answers 503, a group with a member whose entry holds one is skipped as `member_resolution_unavailable`, and an entry in the presence listing that holds one makes the sweep record `enumeration_unavailable`, each with the error `the directory answered an attribute in ranges, which auth reads only for the group member attribute`. Point `LDAP_EMAIL_ATTRIBUTE` and `LDAP_USERNAME_ATTRIBUTE` at single-valued attributes (`mail`, `sAMAccountName`).

### `/register` returns 409 "Local registration is disabled"

The stack is in LDAP mode (`Local registration is disabled; this deployment uses LDAP authentication.`) or in single sign-on mode (`Local registration is disabled; this deployment uses single sign-on.`). Accounts are provisioned on the first successful directory or single sign-on login, not via the register form. Either log in that way or ask the admin to switch `AUTH_METHOD=local`.

### An LDAP sync run ends `failed` with `stopped early: the run lost its database lock; ...`

The run's own Postgres connection was lost, or did not answer within 5 seconds, so it stopped (issue #2193). The changes it had made are kept and the next run does the rest: press **Sync now** when the interval loop is off. If every run ends this way, the auth entry under "Scaling and sizing" in [OPERATIONS.md](OPERATIONS.md#scaling-and-sizing) says what to look for.

## Inventory and visibility

### Empty device list

Happens to non-admin users. Three possibilities, in order of likelihood:

1. **No device groups assigned to your user group.** Ask an admin; the fix is adding a user-group permission on the device group in question. See [ADMIN_HANDBOOK.md](ADMIN_HANDBOOK.md#device-groups-visibility).
2. **Inventory or auth service is returning 503** (after B4, upstream-failure is surfaced rather than silently hidden; the inventory helpers map an unreachable or erroring auth service to 503, the cross-service convention for an unavailable dependency). Check `https://<host>/api/inventory/device-groups/visible-devices?user_id=<self>` in browser devtools network tab; if it's returning 503, check `make logs` for errors in inventory or auth.
3. **All devices in your groups are currently reserved** and **Show reserved resources** is unticked in the topology editor's Equipment Browser (it is ticked by default). Tick it.

To tell (1) from (2): an admin should see the same devices you cannot; if the admin also gets 503 on the helper endpoints, it's (2).

### Deleting a device is refused with `409 device_in_use`, `409 device_cabled`, or `503`

Inventory refuses an admin device delete while wiring still depends on the device (issues #900 and #940). There is no force flag.

- `409` with `"error": "device_in_use"`: a live reservation (PENDING, PENDING_PROVISION, or ACTIVE) holds the device as a booked member, or a non-archived reservation fork routes through it as a transit hop. `reservation_ids` is the union of both; `transit_reservation_ids` is the subset that holds it only as a transit hop, and `transit_reservations` names those by purpose and owner. Cancel those reservations or let them end, then retry. A delete just after a cancel can still precede execution's asynchronous teardown, so wait a moment.
- `409` with `"error": "device_cabled"` (checked after the one above): a cabling connection still names the device on either end. `connection_count` is the true total and `connection_ids` a sample of up to 10. Delete the cables first (Administration, then Connections), then delete the device.
- `503` "Could not verify device is not in use": the reservations or cabling service could not be asked, or gave an answer inventory cannot read, such as cabling's without the connection fields (an older cabling image). The delete fails closed; check both services' health, and after an upgrade confirm cabling was rebuilt.

### The Connections page refuses to share a chain, or to delete or create a cable

Sharing acts on a whole chain: the cable and every cable reached through devices with no driver, such as patch panels. The refusals, each shown in words with device, port, and reservation names:

- `422` (`sharing_not_switch_to_switch`, `sharing_layer1_channel`): an end of the chain is a server, a Layer 3 switch, a device inventory does not know, a Layer 1 switch, or the chain loops back to one switch. A server cabled to the same patch panel as a trunk makes every trunk through that panel unshareable, because HERD records no pairing between a panel's ports. `sharing_chain_too_long` is a chain of more than 100 cables.
- `409 sharing_ports_wired`: execution still holds wiring (a row not released) on a port of the chain. `409 sharing_ports_claimed`: an active reservation wires one of its ports. Wait until those reservations end or are released.
- `409 shared_link_in_use`: making the chain exclusive while more than one active reservation uses it.
- `409 sharing_chain_differs` or `sharing_chain_changed`: the chain changed since the page showed it; reload the list and confirm again.
- `409 shared_chain_delete`, `409 sharing_chain_joined`: deleting one cable of a longer shared chain, or creating an exclusive cable at a device the chain runs through, is refused; make the chain exclusive first.
- `503`: inventory or execution could not answer, so nothing was changed; retry.

### Deleting or renaming a port is refused with `409 port_cabled` or `503`

Inventory refuses to delete a port, or to change its name, while a cabling connection names it (issue #1023). Cabling records a cable's two ports by name, not by inventory's port id, so a deleted or renamed port would leave the cable naming a port that no longer exists. There is no force flag.

- `409` with `"error": "port_cabled"`: `connection_count` is the true number of connections naming the port on either end, and `connection_ids` a sample of up to 10. Delete those cables first (Administration, then Connections), then delete or rename the port, and record the cables again against the new name if needed. A PUT that keeps the current name, or changes only field data, is never refused.
- `503` "Could not verify port is not cabled": the cabling service could not be asked, answered an error, or answered without the connection fields (an older cabling image without the by-port lookup). The delete or rename fails closed; check cabling's health, and after an upgrade confirm cabling was rebuilt.

### Editing a dynamic template's driver or hypervisor, deleting a dynamic template, or deleting a hypervisor is refused with `409` or `503`

A dynamic instance's recipe steps, its teardown included, must run with one driver and on one hypervisor while execution's ledger row for it is live (`CREATING` or `ACTIVE`), even when no instance device exists yet or any more (issues #2004 and #2005). So before inventory changes a dynamic template's driver or hypervisor, deletes a dynamic template, or deletes a hypervisor, it asks execution how many live ledger rows name it. There is no force flag.

- `409` "... cannot be changed while execution still tracks an instance of the template ...", "Cannot delete template: execution still tracks an instance of it ...", or "Cannot delete hypervisor: execution still tracks an instance on it ...": a create is in flight, or a failed create or teardown left a row live. End the reservations that use the template (a cancel runs the teardown), wait for the teardown to finish, then retry. A row a failed teardown left live is retired only by a teardown that succeeds; see `dynamic_instance_keyed_destroy_failed` under Drivers and execution.
- `503` "The execution service could not say whether a dynamic instance still depends on this; nothing was changed. Try again once the execution service answers": execution could not be reached within 3 seconds, or answered something inventory cannot read as a count (an error status, an older execution image without `GET /internal/dynamic-instances/live-count`, a mismatched `INTERNAL_API_TOKEN`). These three writes fail closed while execution is down, by decision; nothing else in inventory needs execution to answer. Check execution's health, and after an upgrade confirm execution was rebuilt; inventory's log line `live_ledger_rows_unknown` names the status, reason code, or error class.
- `409` "Another change to this template or hypervisor is in progress; nothing was changed. Try again": another of these writes held the same template or hypervisor while it asked execution, for up to about 5 seconds. Retry.

Execution's create reads the template and the hypervisor again after it records its ledger row. A create that meets one of these writes logs `dynamic_instance_template_changed_before_create` and is retried with nothing run, or, when the template or the hypervisor was deleted, logs `dynamic_instance_recipe_gone_before_create`, retires its row (no recipe step ran for it), and fails the reservation. The retry stays on the hypervisor its ledger row names: when the change was a move of the template to another hypervisor, the request's instance is still created, and later torn down, on the old hypervisor, with the template's current driver. Deleting the old hypervisor then answers `409` "Cannot delete hypervisor: execution still tracks an instance on it (one being created, or one whose teardown has not finished)" until that reservation ends and its teardown succeeds; end it, or wait, then retry the delete.

During an upgrade that runs the new execution beside an older inventory (one without `GET /templates/{template_id}/recipe-hold/{hypervisor_id}/internal`), every dynamic create logs `nats_message_nak` with `hold template <id>: upstream 404` and is retried with nothing run; it goes on once inventory is upgraded. A create still meeting the old inventory at its fifth delivery, about 81 seconds after the first at the default `NATS_NAK_BACKOFF_SECONDS`, is dead-lettered and its reservation fails; book it again after the upgrade. A `make prod` upgrade recreates every service together, so the window is only the time between the two containers starting.

### The template list or a device's port list answers 500

A record holds a JSON null where inventory needs a value. Before issue #1654 an update that sent `null` for a template's `sections` or a port's `field_data` was accepted and stored a JSON null. A template with a null `sections` is listed and opened with no section, and until it is repaired users who are not admins see `Values withheld` on its devices and ports; a port with a null `field_data` breaks `GET /ports/{id}` and `GET /devices/{id}/ports`. Since #1654 such an update answers 422, but a record damaged earlier stays damaged until it is repaired. Find the damaged records (run these in `docker compose exec postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"`; under `make prod` add `-f docker-compose.yml` after `docker compose`):

```sql
SELECT id, name FROM inventory.device_templates WHERE sections::text = 'null';
SELECT id, name, device_id FROM inventory.ports WHERE field_data::text = 'null';
```

Repair each one as an admin through inventory's API (under `/api/inventory` at the gateway): a `PUT /templates/{id}` with a valid `sections` list repairs a template (its Edit page in the user interface sends the same request; define every field its devices and ports store, each with its type, `password` for a password; the save is refused with 409 and the list of fields still missing until each one is defined), and a `PUT /ports/{id}` with a valid `field_data` object (`{}` when the port template has no required field) repairs a port. Neither update needs the stored value it replaces, so both work on a damaged record; `test_a_port_whose_field_data_is_a_json_null_is_repaired_by_a_put` in `services/inventory/tests/test_ports.py` pins the port repair.

### Palette is empty but Inventory list has devices

The device list of the Equipment Browser shows only DUTs (devices whose driver has the `Management` connection type) that aren't already on the canvas. If your inventory is all infrastructure switches, no device appears there by design.

## Reservations

### Reservation is `FAILED`

A `FAILED` reservation has ended: it holds no device and is kept for audit. Each way into it stages a `reservation.failed` event, which notifies the owner and has execution remove whatever was provisioned. The reservations log says which one it was, in the `action` of the line with the reservation's id:

- `reservation_provision_failed`: a booking that starts now could not set its exclusive devices to `RESERVED` in inventory in three tries. The create answered the 503 of the next entry. Check inventory (`https://<host>/api/inventory/health` and its log), and that `INTERNAL_API_TOKEN` is the same in every service (a mismatch here is the most common cause).
- `reservation_provision_result_failed`: execution reported that it could not create the reservation's dynamic instances; `error_class` names the exception. Execution's log and the reservation's runs say why (see "Drivers and execution" below).
- `reservation_provision_result_conflict`: another reservation holds one of the instance devices execution reported.
- `provision_timeout_failed`: a reservation with dynamic instances was still `PENDING_PROVISION` after `PROVISION_TIMEOUT_SECONDS` (900 by default).
- `reservation_window_elapsed` (issue #898): a `PENDING` reservation's whole window had already elapsed when the expiration sweep reached it: inventory refused its devices at every try (see "Reservation stuck in `PENDING`" below), the sweep was down, or the window was very short. Nothing was provisioned.

Recover: fix the cause and create a new reservation. A `FAILED` reservation stays `FAILED`: cancelling it changes nothing.

### `503 Failed to reserve devices in inventory after retries`

What the create call answers in the first case above (`reservation_provision_failed`): the reservation was stored as `FAILED` first, so it is also in the list. Same fix.

### `409 Time conflict: devices X already reserved`

Exclusive device is already held by another reservation during the window you requested. Options:

- Pick a different window (the calendar makes this easy).
- Cancel the conflicting reservation if you own it.
- Pick a different device.

`PENDING`, `PENDING_PROVISION`, and `ACTIVE` reservations all count as conflicts, so a booking that has not started yet blocks its window, and so does one whose provisioning is still running.

### `409 Reservation changed status during the update (...); nothing was changed`

A PATCH to a reservation lost a race: while it was checking devices, the reservation was cancelled, released, completed by the sweep, or started its activation. The edit was discarded whole (no device change, no event, no inventory write). Reload the reservation and edit again if it is still `ACTIVE` or `PENDING` (issue #994). `409 Reservation was changed by another edit during the update; nothing was changed` is the same for two edits at once.

### `503 Failed to contact cabling service: ...` or `503 Cabling device set returned ...` on an edit of the devices

An edit that adds or removes devices of an `ACTIVE` reservation tells cabling before it is made, and cabling did not answer within 5 seconds or answered an error. Nothing was changed; the page says `The reservation was not changed. Try again in a minute.` first (RES-FORK-27). Check the cabling service (`docker compose ps cabling`, `docker compose logs cabling`) and save again. `Cabling device set returned 404` means that cabling is an older build than reservations, and so does `Cabling validation returned 404`, which a cabling of v0.9.2 answers for a reservation with a topology: upgrade cabling (`docs/OPERATIONS.md`, "Upgrade path").

### `503 Could not verify device visibility; reservations were not returned`

The reservations calendar, for a non-admin, could not get the caller's visible devices from inventory (inventory down, a non-200, or a malformed answer). The calendar refuses rather than show reservations the caller may not be allowed to see (issue #1000). Check the inventory service and retry; admins are unaffected.

### `422 The following devices are not available`

A device's status is not compatible with a booking that starts now (within `RESERVATION_START_GRACE_SECONDS`, 300 by default); a booking for later is judged by its window only. An edit that adds an exclusive device to an `ACTIVE` reservation answers the same text with 400 when the device is not `AVAILABLE`; it does not judge the status of a non-exclusive one.

- **Exclusive devices** must be `AVAILABLE`. If one shows `RESERVED`, it's held by another reservation as a rule. If none holds it, its reservation ended or gave it up while inventory did not answer: HERD sets it `AVAILABLE` by itself, on the first tick of the expiration sweep after inventory answers again (within about a minute at the default `EXPIRATION_INTERVAL_SECONDS`), so check inventory and try again. If it stays `RESERVED`, look in the reservations log for `owed_release_given_up` (inventory answered 1,440 tries with an error) and find it with the query in `docs/OPERATIONS.md`, "Devices left RESERVED with no reservation", which also finds one left by a release before this was repeated. If it shows `OFFLINE` or `MAINTENANCE`, an admin marked it so, and the end of a reservation that had it does not change that: an admin sets it `AVAILABLE` (a scheduled reservation that starts on it leaves it so too, see the same section of `docs/OPERATIONS.md`).
- **Non-exclusive devices** can be `AVAILABLE` or `RESERVED`, but not `OFFLINE` or `MAINTENANCE`.

Check the device's current status in inventory. If `OFFLINE` or `MAINTENANCE` and it shouldn't be, ask an admin.

### `422 All devices must share the same topology type`

You mixed `PHYSICAL` and `CLOUD` devices in one reservation (an edit that would mix them answers 400 with the same text). Split into two reservations, one per topology type. The `CLOUD` instance devices a reservation with dynamic instances already holds do not count on an edit (issue #1030), so keeping them in the device list next to physical devices is fine.

### `422 Template <id> not found in inventory` for a dynamic template you can see as admin

The web app words it `Reservation refused: 1 template was not found. It was deleted, or you cannot see it.`, with the template's name where it has one.

A non-admin sees and books a dynamic template only when its hypervisor names a device group one of their user groups has a permission on (issue #1053); otherwise the template is hidden and the booking answers exactly like an unknown id. Open the hypervisor under **Administration**, then **Hypervisors**, and set **Bookable by device group**. Hypervisors registered before this setting existed are admin-only until an admin sets it.

### `422 Hypervisor '<name>' is disabled; ...`

The dynamic template's hypervisor has **Enabled** unticked (issue #1033). Re-enable it under **Administration**, then **Hypervisors**, or book a template on another hypervisor. A booking taken before the hypervisor was disabled stays `PENDING_PROVISION` and fails at the provision timeout; execution logs `dynamic_instance_hypervisor_disabled` for it and creates nothing.

### Wiring tab says `Wiring was not set up.`

When the reservation started, cabling refused to set up its wiring, so it is `ACTIVE` with no wiring. The tab says why:

- A port is in use by another active booking. The tab names each such port on the reservation's own devices and only counts any other port the wiring needs. The tab says "HERD keeps trying in the background. When the ports this wiring needs are free, HERD starts setting it up by itself and this notice goes away. You have nothing to do.": the expiration sweep asks again on its regular check (at most 5 waiting reservations a check, in turn), and HERD starts setting up the wiring once the port is free (for example when the other booking ends). The owner's detail modal checks on its own.
- The topology uses a device that is not in this reservation, the topology was deleted while the reservation was being made, or the topology could not be wired as drawn. The tab says "HERD does not keep trying by itself.": the sweep asks once more only after the reservations service restarts. Opening the Wiring tab tries again once, with the reservation's current devices and the topology as it was booked (its latest saved version for a reservation that was scheduled for later, or booked through the API with no `topology_revision`). So for a missing device, add it with **Edit Resources**, then open the reservation's Wiring tab again. For a topology that could not be wired as drawn, correct it and save it, then open the tab again; if the notice stays, the reservation keeps the drawing it was booked with: release it and book again from the corrected topology. For a deleted topology, release the reservation and book again from another one; a new booking whose topology uses a device it does not include is refused when it is made, so include every device the topology uses.

While the notice shows, **Edit topology** is disabled: the editor cannot load a fork that was never created. The owner also gets one notification titled "Wiring not set up" for each new refusal (unless they turned it off in **Settings**); a retry that hears the same answer sends nothing more. When the refusal clears because HERD could create the reservation's wiring after all, the owner gets one notification titled "Wiring no longer blocked", under the same Settings toggle. It means HERD has started setting up the wiring, not that it is finished: if a row then fails, the Wiring tab shows it with a Retry button.

### Reservation stuck in `PENDING`

A `PENDING` reservation activates automatically when its start time passes. If it's past start time and still `PENDING`:

- The expiration task runs every `EXPIRATION_INTERVAL_SECONDS` (60 by default, 5 under `make up`); allow that much drift.
- If the reservations log has a `Scheduled activation deferred for <id>: inventory flip failed; retry next tick` warning (action `scheduled_activation_deferred`), inventory did not take the reservation of the devices. The reservation goes back to `PENDING` and every later run of the task tries again until its window ends, when it becomes `FAILED`. Check inventory and `INTERNAL_API_TOKEN`; no restart is needed.
- If neither explains it, look for `Expiration cycle failed (<class>)` errors, which name what stops each run. The loop goes on after one. If the log, read from the service's start, has no `Expiration loop started` line, restart the service.

## Topology editor

### `Cannot connect PHYSICAL and CLOUD devices: topology types must match`

You connected a `PHYSICAL` device to a `CLOUD` one (the toast names the two types in the order you connected them). The canvas places both kinds, but it refuses to connect them, and a booking that mixes them is refused with `All devices must share the same topology type`. Remove one kind from the topology and start a separate topology for it.

### L1 edge shows red "no path"

No physical cabling path between the two DUTs through known L1 switches. Either:

- Physical cabling really doesn't connect them (use a different path).
- The relevant L1 switches and cabling entries are missing from inventory; ask an admin to add them.

### A line shows red "its Layer 1 cable is taken by another line"

Two links between different device pairs may not share a cable that has a Layer 1 switch at one end, because one cross-connect cannot carry both. The editor's check found that this line has a cable path only through a cable another pair of the canvas already uses (`layer1_path_taken`). In a live edit, a Commit with such a line is refused with `409 fork_links_unwireable` before anything is built or released; an activation builds the other links and logs one `fork_links_unwireable` warning. Re-draw the line on other ports, or ask an admin to record another Layer 1 cable. A link that was wired before this rule existed keeps its path.

### L1/L2 edge shows "uncabled port"

One or both chosen ports have no recorded physical cabling. Pick a different port or ask an admin to record the cable.

### A live-edit line shows red "no cable path on the chosen ports"

In a live reservation edit, the draft autosave asks cabling to check the canvas, and this
line's two ports are each cabled but no cable path joins them (issue #1066). The device pair
can still be reachable through other ports, so the editor's own check passes; the fork save
will not wire the line on other ports instead. The mark does not block **Commit to
reservation**: the commit wires every other line and its toast names the skipped ones.
Re-draw the line on ports a cable path joins, or ask an admin to record the missing cable.

### L3 validation or fork save fails with `503 l3_config_unavailable`

The L3 validation pass (ADR 0014) fetches each L3-carrying switch's latest
inventory config version, up to 8 concurrently, and must finish the whole pass
within a 12 second deadline. At a typical 4 second inventory response time,
that budget covers roughly three concurrent rounds, about 24 L3 switches, before
the deadline trips and the pass fails closed with `l3_config_unavailable`. A
topology with more L3 switches than that, or against a slower inventory,
refuses validation and save on this timeout rather than validating a partial
result. Retry once inventory latency recovers; there is no per-request
workaround, since the deadline exists so a slow inventory never lets an
unverified route land.

## AI topology generation

### `409 Inventory shifted during generation`

Between the LLM's proposal and the device resolver's fetch, a device the LLM wanted became unavailable (reserved, status changed, or missing). Regenerate.

### `422 topology_unconnectable` during AI generation

After the repair budget (`AI_GENERATE_MAX_REPAIRS`, default 2) the proposal still names role pairs that no available devices can connect (issue #828). The body lists each pair by role and template. The lab's cabling has no path between any available device of the two templates: add the missing cables or devices, free a reserved device, or regenerate with a prompt that steers the model to other templates. See [AI_GENERATE.md](AI_GENERATE.md).

### `422 topology_unwireable` or `503` during AI commit

Commit re-validates the saved canvas against cabling before the reservation is created (issue #827). A `422 topology_unwireable` names each bad edge by role; the new topology is deleted, so nothing is left behind, unless the answer also says that it could not be deleted. A `503` means cabling could not answer, and the commit fails closed; check cabling's health and retry. See [AI_GENERATE.md](AI_GENERATE.md#commit-time-wireability-check).

### `The reservation was booked, but reservations' answer could not be read` during AI commit

The reservation exists and so does its topology; the commit answers 502 only because it could not read the new reservation's id. Find the reservation on the Reservations page and use it, or cancel it before you commit again: a second commit for the same window is refused if any of its devices is exclusive, and books a second reservation if every one can be shared. Requested device configurations were not applied. The `ai_commit_booking_answer_unreadable` warning of ai-orchestrator names the topology and the `outcome`. The commit learns that outcome by asking cabling to delete the new topology, which cabling refuses while a reservation holds it. `Failed to create reservation: reservations' answer could not be read` means the topology was deleted: nothing was booked, and you can commit again. `The reservation may have been booked` means cabling gave no usable answer either: look on the Reservations page first, and for a topology with that name. `Failed to create topology: cabling's answer could not be read` is the same one step earlier: nothing was booked, and an empty topology with that name may be left to delete. `Failed to create topology: cabling answered HTTP <status>` leaves the same question: the topology may have been stored before the error, and cabling's own log says why it failed. The first three sentences may say `reservations answered with an error (HTTP 500)` in place of the unreadable answer; they mean the same, and reservations' own log says why.

### `The reservation may have been booked: no clear answer came from reservations` during AI commit

The commit waits 163 seconds for the booking: what the time limits of reservations' own requests add up to, and 30 more. The request was sent and no answer came in that time, or the connection dropped, so the booking may still be running, and the commit keeps the topology. Wait a minute, then look on the Reservations page. If the reservation is there, use it or cancel it before you commit again. If it is not, or it reads FAILED, delete the topology and commit again. The `ai_commit_booking_no_answer` warning of ai-orchestrator names the topology and the error class, or the status when something between the two services answered with a status of its own; if it repeats, check how long inventory and cabling take to answer reservations. `Failed to create reservation: reservations could not be reached` is a different case: nothing was sent and nothing was booked, so you can commit again. While reservations is down cabling refuses to delete the new topology, since it cannot check that no reservation holds it, and the message then says that the topology may be left; delete it once reservations is back.

### `The new topology "<name>" could not be deleted and may be left in your topologies` during AI commit

The sentence before it says why the commit was refused; nothing was booked. The commit then tried to delete the topology it had made and cabling did not confirm it: cabling is down, or it cannot ask reservations whether the topology is in use. Find the topology by that name on the Topologies page and delete it. If it is not there, the delete worked and only its answer was lost. The `rollback_topology_delete_failed` or `rollback_topology_delete_refused` line of ai-orchestrator holds the topology's id.

### `No usable answer came back, so the topology and the reservation may have been created` during AI commit

The page got no answer to its commit, or one it cannot use: the connection dropped, the browser or a proxy in front of HERD gave up, or the gateway answered for a service it could not reach. The commit goes on without the page. Wait a few minutes, then look for the reservation on the Reservations page and for the topology, by the name in the message, on the Topologies page. If both are there, the commit worked. If neither is, commit again. A topology without a reservation can be deleted.

### `the reason cannot be shown here (HTTP <status>)` during AI commit

Another service refused a step with an answer that has no sentence for a person, or whose sentence names something by an id that is not one of the proposal's devices. The status is the service's own. ai-orchestrator logs one warning for it, `ai_commit_refusal_unreadable` (the answer could not be read) or `ai_commit_upstream_text_withheld` (it held an id), and the refusing service's own log says why.

### `Failed to fetch devices` during AI commit

The commit carries a device configuration, so before it judges one it reads the proposal's devices from inventory as you see them, and inventory gave no answer it could use. Nothing was written: check inventory's health and commit again. `Failed to create reservation: <roles> not found in inventory` means a device was deleted since the proposal was made, or you can no longer see it: generate the proposal again. ai-orchestrator logs one warning for the first, `ai_commit_devices_fetch_failed`.

### `422` with `config holds more than one schema check covers`

The configuration is larger than HERD checks against its own schema for the device's connection type (CFG-SCHEMA-17): the check holds about 11,000 routes, about 6,700 interfaces, or about 26,000 VLAN assignments in one configuration. Creating or restoring a configuration version, a `configure` run, and an AI commit all answer it. No version was stored and nothing was sent to the device; a `configure` run is recorded `FAILED` with the same text. A version stored earlier can still be read; applying one past this size reports `execution answered HTTP 422`, and the run's error holds the text above. Send a smaller configuration: leave out entries the device does not need HERD to hold. A driver that takes its configuration in a more compact form, such as a list of command lines, can publish a schema of its own (`config_schema()`, [DRIVERS.md](DRIVERS.md)); the same bounds hold there, for the form it takes.

### `422` during AI commit with a config-validation error

The LLM produced a `config` key that isn't on the allowlist (`vlan`, `ip`, `hostname`, `description`), or put a config on a non-`Management` connection type. Either accept the proposal without `apply_configs`, or regenerate with a prompt that steers the LLM away from that config.

See [AI_GENERATE.md](AI_GENERATE.md#device-configs-the-allowlist).

### `Topology created, but N device configs failed to apply`

The commit toast says how many device configs failed; each failed `config_results` row carries `status: failed`, and a missing grant reads `error: Admin access or device manage grant required`. The `/execute` endpoint requires admin for most actions, but allows a non-admin to run the `configure` action when they hold an ACL `manage` grant on the device. A non-admin commit with `apply_configs=true` that lacks `manage` on a device will see a failed config row for it. This is by design: the topology and reservation are still created successfully; only the config step failed.

Fix: either uncheck **Apply device configs** in the commit dialog, or have an admin run the configs separately via the execution service.

### `Topology created, but N device configs could not be confirmed and may have been applied, so check them`

The commit does not know how the configuration push for those devices ended: each such `config_results` row carries `status: unknown`. An `error` starting `not confirmed` means execution answered and the answer could not be read, or was an error that does not say whether the device was configured (`execution answered HTTP 500`); one starting `no answer from execution` means no answer came. Execution answers only once a configure ends, and the push waits `EXECUTION_TIMEOUT_SECONDS` plus 30 seconds, so the configure may still be running or may have finished. Its execution run record holds the outcome. If ai-orchestrator and execution were given different `EXECUTION_TIMEOUT_SECONDS` values, give both the same one; compose passes the one variable to both. A toast that says devices `were not attempted before the time limit` means the commit's `AI_COMMIT_CONFIG_DEADLINE_S` (300 seconds) passed before their turn: those devices were not configured.

### `The AI model did not answer in time; no topology was generated. Retry the request.`

`POST /api/ai/generate` answered 504: a model request took longer than `AI_STRUCTURED_CALL_TIMEOUT_S` (300 seconds), or all of the request's model requests together passed `AI_STRUCTURED_DEADLINE_S` (600 seconds). The model endpoint is stalled or slower than those bounds. Check the endpoint; a slow self-hosted model that honestly needs longer needs both values raised together, the deadline to at least the per-request value times the requests that must fit ([ENV_VARS.md](ENV_VARS.md)). Template identity suggestions, recipe drafting, and purpose classification have the same bounds and answer their usual 502 when they run out.

### The assistant is still answering an earlier question, though nothing is being answered

Another window may be asking in the same conversation, or its reader left and the answer is still being made; it ends within `ASSISTANT_OVERALL_DEADLINE_S` (90 seconds by default). If ai-orchestrator was killed in the middle of an answer (not stopped: a stop ends its answers), the conversation stays held until the service has started again, or at the latest until 45 seconds after that deadline. Wait, or start a new conversation. The hold is in the database, `turn_id` and `turn_held_until` of `ai_orchestrator.assistant_conversations`; there is nothing to clean up. ai-orchestrator has no session `idle in transaction` while it waits for the model (AI-POOL-1), so one that stays so in `pg_stat_activity` is a defect worth reporting.

### AI button is disabled in the topology editor

By design: when no AI provider is configured (for `anthropic`, neither `AI_API_KEY` nor `AI_BASE_URL` is set; for `openai_compat`, no `AI_BASE_URL`), `GET /api/ai/status` reports `"enabled": false` and the frontend shows the **Use AI** button disabled, with the reason on hover. To re-enable the feature, set the key in `.env` and run `make up` (`make prod` on a production host), which recreates the ai-orchestrator container with the new environment (`make restart` only restarts containers with the environment they were created with, so it does not pick up a `.env` edit), or set it in the config UI and click **Save and Restart**. You can check the current state by hitting `/api/ai/status` directly; it is unauthenticated. `"degraded": true` there means the settings are present but the provider could not be built; `reason` names the exception class and the ai-orchestrator log says why.

### Create with AI is not in the Administration menu

By design: the page is off until `AI_ADMIN_ASSISTANT_ENABLED` is `true` (the default is `false`), and `GET /api/ai/status` reports it as `admin_assistant`. An admin who opens `/admin/create-with-ai` meanwhile reads that the assistant is off. Set the variable in `.env` and run `make up` (`make prod` on a production host); `make restart` does not pick up a `.env` edit. The configuration page has no control for it. When the menu says instead that the AI status could not be loaded, ai-orchestrator did not answer: press Retry, then read its log. With the page on and no AI provider, **Draft plan** for a text and **Refine plan** stay off with the reason beside them; a table can still be drafted when the admin matches its columns to the fields by hand, and the plans already made can still be read and confirmed.

### `400` on `POST /generate` naming an uploaded file

Symptom: the AI generate request answers 400 and no proposal is made. The detail names the
file or the archive, and a tgz refusal ends in `nothing was extracted`. Any one refused
file fails the whole request; no text from the other files is used. The route checks the
files after the provider and quota gates and before it reads inventory, so a refused
upload costs inventory nothing. A refused PDF or tgz logs one WARNING, `pdf read refused`
or `tgz read refused`, with an `outcome` and nothing from the file; the other 400s show in the
access log only, so the response body is the record. Defaults first, then each message
(`services/ai-orchestrator/app/routes/generate.py` and `app/services/extractor.py`; see
[AI_GENERATE.md](AI_GENERATE.md#file-uploads) and rules AI-UPLOAD-1 to AI-UPLOAD-29 in
`docs/specs/ai-features.md`):

| Limit | Default | Setting |
|---|---|---|
| Files per request | 5 | `UPLOAD_MAX_FILES` |
| Bytes per file | 5242880 (5 MB) | `UPLOAD_MAX_FILE_BYTES` |
| Extracted text, all files together | 80000 characters | `UPLOAD_MAX_EXTRACTED_CHARS` |

The text budget is not a refusal: a file cut at it is returned with `truncated` set. The
tgz limits below are constants in the code, not settings.

| 400 detail | Cause |
|---|---|
| `Too many files: limit is 5, got N` | More file parts than `UPLOAD_MAX_FILES`; checked before any part is read. |
| `File '<name>' exceeds limit of 5242880 bytes` | One file is over `UPLOAD_MAX_FILE_BYTES`; the read stops at the chunk that crosses it. |
| `Upload total exceeds limit of 26214400 bytes` | All files together are over the file count times the per-file limit. The count check and the per-file check run first, so no request can reach this one at any setting. |
| `Unsupported file type '<ext>' for <name>. Accepted: .pdf, .txt, .md, .json, .xml, .tgz, .tar.gz` | Any other extension, or none (`<ext>` is then empty). |
| `Failed to parse PDF (<ExceptionClass>)` | pdfplumber could not read the PDF; the class name is all that is returned. |
| `PDF extraction not available: pdfplumber is not installed` | The ai-orchestrator image lacks pdfplumber; rebuild it. |
| `Failed to read tgz archive (ReadError)` | Not gzip, a stream that ends early or is corrupt, a wrong checksum, or a bad first tar header. A bad header after at least one good member is read as the end of the archive and the earlier members are used; a bad header after a pax or GNU long-name header is this 400. |
| `Failed to read tgz archive (RecursionError)` | Several hundred pax or GNU long-name headers in a row, more than the reader can follow. |
| `The tgz archive has more than 10000 entries; nothing was extracted` | Over 10,000 members of any type (an archive of exactly 10,000 extracts). |
| `The tgz archive extends past 104857600 bytes uncompressed; nothing was extracted` | The reader would have to read or skip past 100 MiB of decompressed stream. |
| `The tgz archive has more than 65536 bytes of pax extended headers and GNU long names in front of one member; nothing was extracted` | Over 64 KiB of those headers together before one member, each counted rounded up to its 512-byte block. |
| `The tgz archive has more than 4096 bytes of pax global headers; nothing was extracted` | Over 4 KiB of pax global headers in the archive, counted the same way (`git archive` writes 52 bytes). |
| `The tgz archive has a sparse member, which is not supported; nothing was extracted` | A sparse member in any GNU format, or any pax record whose keyword starts with `GNU.sparse.`. |
| `The tgz archive has a tar header record over 1048576 bytes (a pax extended header or GNU long name); nothing was extracted` | One pax extended header or GNU long name over 1 MiB, or one read over 1 MiB from the decompressed tar stream. The 64 KiB header ceiling refuses such a header first, so this is the second line and no upload reaches it. |
| `The tgz archive needs more memory to read than the reader allows; nothing was extracted` | The tgz reader's process (issue #1409) reached its 192 MiB address-space limit. The limits above refuse every known shape that needs much memory first; an honest archive reaches this only with `UPLOAD_MAX_FILE_BYTES` or `UPLOAD_MAX_EXTRACTED_CHARS` raised far past their defaults. |
| `The tgz archive needs more than 5 seconds of processing to read; nothing was extracted` | The tgz reader's process used its 5 CPU seconds; the slowest honest archive measured took half a second. An archive inside every limit above can still cost more, for example thousands of members each behind tens of kilobytes of pax records. |
| `The tgz archive took longer than 15 seconds to read; nothing was extracted` | The tgz reader's process ran 15 seconds of wall time; on a host this loaded, retry. |
| `The tgz reader was ended by the kernel (memory or hard CPU limit); nothing was extracted` | The tgz reader's process was killed by the kernel. |

The extractor repeats the file count and per-file checks (`Too many files: ...` and `File
'<name>' is N bytes, exceeds limit of M`) as defense in depth; the route's chunked read
refuses first, so a request does not reach the second wording.

Fix: have the user shrink or re-create the file (a smaller or fewer set of files, a
plain-text export in place of a rejected type, an archive without sparse members or
oversized binaries), or, for the three settings, raise them in `.env` and run `make up`
(`make prod` on a production host), which recreates the ai-orchestrator container with the
new environment, or raise them in the config UI and click **Save and Restart** (the
settings are listed in [ENV_VARS.md](ENV_VARS.md)). `make restart` does not pick up a `.env`
edit: `docker compose restart` keeps each container's creation-time environment. A raised `UPLOAD_MAX_FILE_BYTES` does not lift the fixed tgz
ceilings. A 500 `The tgz reader failed; nothing was extracted` is usually not the file's fault: the
tgz reader's process could not start, could not apply its limits, or broke its protocol, or its walk met an error it does not name;
check that the image installs `herd-common` (the process imports its tar reader), and
report it with the ai-orchestrator log line `tgz read refused` and its `outcome`. The PDF reader's limits (memory, CPU, wall time, and how many PDFs are read at
once) are fixed too, and its 400, 500, and 503 refusals are listed in
[AI_GENERATE.md](AI_GENERATE.md) (issue #1202).

## Drivers and execution

### Driver upload fails with `422`

File type or size issue. Allowed: `.zip` or `.tar.gz`, at most `DRIVER_MAX_SIZE_BYTES` (10 MB by default; `File too large: max <n> bytes`, or a 413 `body_too_large` for a file well over it). Check filename and size. A package under that cap is still refused when its `driver_metadata.json` is over 1 MiB (`driver_metadata.json is larger than 1048576 bytes; nothing was stored`) or a `.tar.gz` holds a pax extended header or GNU long name over 1 MiB (`Driver package has a tar header record over 1048576 bytes ...`), or is past one of the tar ceilings (`Driver package has more than 10000 entries; ...`, `... more than 104857600 bytes uncompressed, headers and padding included; ...`, `... more than 1048576 bytes of pax extended headers and GNU long names in front of one member; ...`, `... more than 4096 bytes of pax global headers; ...`, `Driver package has a pax global header that sets a member size, which is not supported; ...`, or `Driver package has a sparse member, which is not supported; ...`, the last for an archive made with GNU tar `-S`); nothing is stored. See [DRIVERS.md](DRIVERS.md).

### Driver upload fails with `409`

The driver `name` is already taken. Pick a different name; names are unique.

### Execution run status `TIMEOUT`

The driver method took longer than the configured timeout: `EXECUTION_TIMEOUT_SECONDS` (30 by default), `STATUS_CHECK_TIMEOUT_SECONDS` (10) for `status`, or `RECIPE_TIMEOUT_SECONDS` (300) for a dynamic recipe's steps. The run's `error` is `Execution timed out after <n>s`. Either optimize the driver or raise the timeout.

### Execution run status `FAILED` with `driver could not start a thread or process: a limit refused it`

The driver tried to start a thread or a process and a limit refused it (issue #1747). Three limits can: the execution container's process limit (`EXECUTION_PIDS_LIMIT`, 1024 processes and threads for the whole container by default), `DRIVER_RLIMIT_NPROC` when it is set (off by default; it counts every process and thread of the service's uid on the whole host, other stacks and host logins included), and an address space too full for a new thread's stack (`DRIVER_RLIMIT_AS_BYTES`). Check, in that order: `docker stats --no-stream` for the execution container's PIDs (near the limit means many driver calls at once, or one driver that starts processes or threads without stopping; the service's log names the run and the driver's own error in its `Driver call raised` line); whether `.env` sets `DRIVER_RLIMIT_NPROC` (unset it, or raise it above everything that uid runs on the host); and whether the driver loads large libraries (raise `DRIVER_RLIMIT_AS_BYTES`). Raise `EXECUTION_PIDS_LIMIT` only for drivers that legitimately start many threads, then `docker compose up -d execution` to apply it. A driver that catches the refusal itself shows its own error instead of this text.

### Execution run status `FAILED` with `driver not started: the execution service could not start a thread or process (EXECUTION_PIDS_LIMIT)`

The execution service itself could not start this call's driver process, or the thread that watches it, so no driver code ran (issue #1747). The container was at its process limit when the call arrived: usually another driver call is holding it there, one that starts processes or threads without stopping, and that call is the one to look for (its run fails with `driver could not start a thread or process: a limit refused it`, or times out). The container returns to normal on its own once that call ends, at the latest at its timeout (`RECIPE_TIMEOUT_SECONDS`, 300 seconds, for a recipe step; 30 for other actions). Meanwhile an authenticated `/api/execution` request that needs a new worker thread fails with a 500 and records no run, and the container's health check fails; after about 75 seconds Docker marks it unhealthy and the gateway stops routing `/api/execution`, so requests to `/api/execution` through the gateway fail until a health probe passes again. If `docker stats --no-stream` still shows the execution container's PIDs near its limit after every call has ended, a driver left a process in a session of its own: run `docker compose restart execution`. Retry the call afterwards; it failed before anything reached the device.

### The execution container restarts at startup with `WorkerPoolStartFailed`

`docker compose logs execution` shows `WorkerPoolStartFailed: the container's process limit is <limit> (<file>), below the worker pool's <P> threads ...` or `WorkerPoolStartFailed: the worker pool could not start its <P> threads (RuntimeError): a thread start was refused ...`, and the container exits and starts again over and over (under the development reloader it stays up but serves nothing). The service starts its whole worker pool, `min(32, CPUs + 4)` threads, before it serves (issue #1747), and the container's process limit, `EXECUTION_PIDS_LIMIT`, is too low to hold them next to what the container already runs: below about the pool's size plus 10 it cannot start. Set `EXECUTION_PIDS_LIMIT` in `.env` to the value the message names or more (the default, 1024, fits every pool size), then `docker compose up -d execution`. If `docker inspect --format '{{.HostConfig.PidsLimit}}' <execution container>` already shows more than that and the start is still refused, a limit outside the container refuses it (for example a systemd slice's `TasksMax` on the host), which the service cannot read. A message ending `within 30 seconds (BrokenBarrierError)` means the threads were started but were not all running within 30 seconds, which a heavily loaded host can cause; restart the container once the load drops.

### Execution run status `FAILED` with `driver load failed: DriverPackageError`

The driver package validation failed. Execution's log line `Driver load failed on run <id> (DriverPackageError): Driver validation failed: ...` names what is wrong, for example `driver.py must define a class named Driver`, `Missing driver.py at package root`, or `Driver class is missing required method: <name>`. `DriverDigestMismatchError` means the downloaded package is not the one the device's template names, usually because the driver file was replaced in between, and `DriverDigestInvalidError` that the template names no usable SHA256: start the run again ([DRIVERS.md](DRIVERS.md#debugging-tips) says what to do when it comes back). Any other class means the package could not be downloaded or extracted. Confirm `driver.py` exists in the package root and defines `Driver` with a plain top-level `class Driver` statement that provides the required methods for its connection type (the check parses `driver.py`; it does not import it). See [DRIVERS.md](DRIVERS.md), "Package structure".

### A reservation owner's run list is missing runs, or answers `503 Could not verify device visibility`

A non-admin's `GET /api/execution/runs?reservation_id=` lists only the runs on devices
inside their device-group visibility. A wiring run on a transit switch the owner cannot
see is left out, and its transcript (`GET /api/execution/runs/{id}/commands`) answers 404
`Execution run not found`, exactly like an unknown run. Runs a dynamic-resource recipe
makes are filed under the hypervisor, which is not a device, so only admins see them. An
admin sees every run. `503 Could not verify device visibility; nothing was returned.
Retry the request.` means execution could not get the caller's visible devices from
inventory (inventory down, a non-200, or a malformed answer); it returns no rows rather
than an unfiltered list. The same lookup backs `GET /api/execution/device-health/{id}`,
which answers a device outside the caller's visibility as an unpolled device
(`UNKNOWN`). Check inventory's health and logs, then retry.

### Retrying a run answers 409 `... cannot be retried; start a new run instead`

A run stores its keyword arguments masked, so a retry of a run whose configuration was
masked reads the configuration back from the config version the run names. Inventory's
apply paths (Apply now and scheduled applies) always name one. Three answers:

- 409 `This run stores its configuration masked and names no config version to read it
  back from, so it cannot be retried; start a new run instead`: the run was started
  directly through `POST /api/execution/execute` (the AI commit path does this) without a
  `config_version_id`.
- 409 `The configuration this run pushed could not be read back from its config version,
  so it cannot be retried; start a new run instead`: the version is gone, or masking it
  does not give the stored copy.
- 503 `Could not read the run's config version; nothing was retried. Retry the request.`:
  inventory could not answer.

For the first two, start a new run or re-apply the config version from the device page. A
run that does not record whether it was a dry run is refused with its own 409 (see
[ROLES.md](ROLES.md#retry-a-failed-run)).

### Scheduling a config apply answers `422 reservation_id must reference an active reservation ...`

A `reservation_id` on `POST /api/inventory/devices/{id}/config-versions/{vid}/schedule`
must name a reservation that is `ACTIVE` now and holds the device and, for a non-admin,
one the caller owns (`reservation_id must reference an active reservation you own that
includes this device`; an admin sees `... an active reservation that includes this
device`). A reservation that has not started, has ended, or books other devices is
refused, even when the caller owns another reservation that holds the device. Drop the
field or send the right reservation. `503 Could not verify the reservation; nothing was
scheduled. Retry the request.` means the reservations service could not answer; the
inventory log line `Reservation check for schedule on device ... failed` says why.

### A scheduled config apply stays `pending` past its time, or ends `skipped` with `could not check in time ...`

Before it sends a scheduled apply, inventory checks that the creator may still configure the device
and that the reservation is active. While acl, auth, or reservations cannot answer, the job waits
and is tried again; it is `skipped` once that has lasted `APPLY_JOB_CHECK_RETRY_SECONDS` (600 by
default). A later apply of the same device waits behind it. See "ACL, auth, or reservations was
down when a scheduled config apply came due" in [OPERATIONS.md](OPERATIONS.md#disaster-scenarios).

### A manual port action answers `409 port_protected`, `422 This device has a protected port ...`, or `503 Could not read the device's protected ports from cabling`

A protected port is an end of a connection an admin shared between two switches (ADR 0019). HERD never puts one in a reservation's VLAN and never cross-connects it, so `POST /api/execution/execute` and a run retry refuse `connect_ports` and `add_to_vlan` on it with `409 port_protected` before any run row is written, and refuse `disconnect_ports` and `remove_from_vlan` on it too, since HERD removes such a port from a cross-connect or a VLAN only to undo its own wiring. Port names are compared without regard to case or surrounding spaces; a vendor alias such as `Et1` for `eth1` is not recognized. To act on the port, an admin makes the chain exclusive again on the Connections page (refused while more than one active reservation uses it). The 422 means the call named a port some way other than as a string under `port`, `port_a`, or `port_b`, or carried a key other than those and `vlan_id` and `tag`, on a device that has a protected port; send the ports in those fields only. The 503 means cabling gave no usable answer to `GET /internal/protected-ports` (a 404 included, from a cabling older than the route): nothing was run, and a retry works once cabling answers. The same cause defers every wiring pass whose fork names a device, and after the fifth delivery dead-letters it (see [OPERATIONS.md](OPERATIONS.md#upgrade-path)).

### `POST /api/execution/execute` answers `422 reservation_id must reference a reservation ...`

A `reservation_id` in the body must name a reservation that holds the device and, for a
non-admin, one the caller owns (`reservation_id must reference a reservation you own that
includes this device`; an admin sees `... a reservation that includes this device`).
Drop the field or send the right reservation. `503 Could not verify the reservation;
nothing was run. Retry the request.` means the reservations service could not answer.

### Log action `vlan_delete_unjudged`

When a reservation's last membership in a VLAN is released, execution deletes the VLAN
definition from each switch where HERD's `create_vlan` created it (see
`vlan_delete_skipped_not_created` below), unless another live allocation holding
the same number reaches the current cabling component of one of those switches, or a
membership row on one of them keeps the number in use through another allocation. This line
means cabling could not answer that question (its fabric lookup failed), so no
`delete_vlan` ran for that allocation: the empty definition stays on the listed
switches, the allocation is already released, and nothing retries the delete. Once
cabling is healthy, remove the definition by hand on each switch the line names, after
confirming no live reservation uses that VLAN number there. See
[DRIVERS.md](DRIVERS.md#when-methods-are-called-1).

### Log action `vlan_delete_skipped_not_created`

An INFO line, not a failure (issue #1769). When the allocation was released, the switches
in `switch_ids` kept the VLAN on purpose: HERD's `create_vlan` there did not answer
`created: true`. HERD removes from a switch only what it put there, so it left the VLAN,
with any memberships the site configured, in place. The VLAN on a listed switch may still
be one HERD made; the line cannot tell. It is logged when:

- the VLAN was the site's own before HERD used the number (`created` false);
- the driver does not report `created` (every driver written before the field existed),
  or the allocation was made before the upgrade that added this record (it has no record
  either way);
- an earlier allocation of the same number created the VLAN and its delete never ran
  (failed, unjudged, stopped by an upstream read, or skipped because another allocation
  had the number in use), so this allocation's `create_vlan` found it present;
- this allocation's own `create_vlan` created the VLAN, but HERD asked again before it
  recorded the answer, and the second answer found the VLAN present: an in-line retry
  after an attempt that failed or timed out but landed, a later apply's retry after every
  attempt failed and one landed, or a crash or database error before the answer was
  recorded.

To tell them apart, list the switch's runs, newest first, as an admin:
`GET /api/execution/runs?device_id=<switch id>&limit=500`. Each run carries `action`,
`status`, the VLAN number in `input_params.method_kwargs.vlan_id`, and the driver's answer
in `output`. For the VLAN number in the line:

- a SUCCESS `create_vlan` run whose `output` has `"created": true`, from this reservation
  or an earlier one, with no SUCCESS `delete_vlan` run for that number after it: HERD
  made the VLAN. An earlier reservation's leftover usually also has an earlier line for
  that number and switch: `vlan_delete_unjudged`, `vlan_delete_upstream_failed`,
  `vlan_define_undo_unjudged`, or (lines with no action field) `delete_vlan for VLAN <n>
  failed on switch <id>`, `delete_vlan undoing VLAN <n> on switch <id> ... failed`, or
  `Skipping delete_vlan for VLAN <n>: the number was re-allocated`;
- a FAILED `create_vlan` run of this reservation for that number before the SUCCESS one
  (for a timeout its `error` is `Execution timed out after <n>s`), with the log line
  `create_vlan for VLAN <n> failed on switch <id>`: the create may have landed before
  the retry found it present, so the VLAN may be HERD's (an `error` that starts with
  `driver login failed:` never reached `create_vlan` and proves nothing);
- a `create_vlan` run for that number left `PENDING` (the service stopped before it
  wrote the result) before the SUCCESS one: the create may have landed, so the VLAN may
  be HERD's;
- the first `create_vlan` run for that number on the switch answering `"created": false`,
  with none of the above: the VLAN was most likely the site's own, and nothing needs
  doing. An in-line retry looks the same in the runs, since a run records only its last
  attempt; its trace is in the execution log, as a WARNING with `driver_action`
  `create_vlan` and `device_id` the switch's id, written inside that run's window. When
  the failed attempt returned failure, a timeout included, the line's action is
  `wiring_driver_call_failed` and its message is `Wiring driver call create_vlan on
  device <switch id> returned failure on attempt <n> of 3`; when it raised, the action
  is `wiring_driver_call_raised` and its message is `Wiring driver call create_vlan
  raised <ClassName> on attempt <n> of 3: <error text>`. Either line means an earlier
  attempt may have created the VLAN, so it may be HERD's. To place a line in the
  window: the log's `timestamp` is `YYYY-MM-DD HH:MM:SS`, whole seconds with the
  fraction dropped (not rounded) and no zone, in the container's local time, which is
  UTC: the execution image keeps its Debian base's UTC default and the compose files
  set no zone (a deployment that sets `TZ` or mounts `/etc/localtime` shifts it); the
  run's `started_at` and `completed_at` are UTC to the microsecond. Round both down to
  the second and compare to the second: the line is in the window when its `timestamp`
  is at or after the rounded `started_at` and at or before the rounded `completed_at`,
  so a line written in the same second as `started_at` counts even though it reads as
  earlier. Neither line carries the VLAN number, so when two runs for different VLANs
  overlap on the same switch, device and time cannot tell their lines apart, and a
  line inside both windows may belong to either run. With more than one execution
  replica, "the execution log" means the logs of every replica: the line is in the log
  of the replica that ran the call;
- no `created` key in any `create_vlan` run's `output`: the driver does not report it,
  and HERD cannot tell; check the switch's own history.

When the VLAN is HERD's, remove it by hand on each listed switch, after confirming no live
reservation uses that VLAN number there. The related line
`vlan_define_undo_skipped_not_created` is the same decision for a definition that lost to
a release before it was recorded.

### Log action `vlan_delete_upstream_failed`

The same situation from the inventory side (issue #1209): a `delete_vlan` could not start
because the read of the switch or its template failed: inventory answered anything but
the record or a 404 (a 5xx, a 401 or 403 during an `INTERNAL_API_TOKEN` rotation, a
malformed body) or could not be reached. No driver call ran on the switches the line
lists in `switch_ids` (the failing switch and the ones of the same allocation not tried
after it), so the empty definition stays on them; the allocation is already released,
the pass went on with the other allocations, and nothing retries the delete.
`error_class` names the exception class only. First find out why the read failed: a 401
or 403 means execution's `INTERNAL_API_TOKEN` does not match inventory's (a rotation
that has not reached every service, which waiting will not fix; restart every service
with the same token), while a 5xx or a connection failure means inventory itself was
unhealthy. Once the read works again, remove the definition by hand on each listed
switch, after confirming no live reservation uses that VLAN number there. Leaving a
switch in a known-good state is otherwise the switch driver's job; see
[DRIVERS.md](DRIVERS.md#when-methods-are-called-1).

### Wiring row `FAILED` with `driver load failed: <ClassName>`

The switch's driver package could not be loaded when execution tried to apply the
wiring, so no driver call ran. The reason tells the two cases apart (issue #1002):

- `driver load failed: ConnectError` (or another transport class) with no prefix: the
  package download failed, usually because inventory or package storage was briefly
  unreachable on a cold driver cache. The row is retryable in its own direction: the
  background retry tick picks it up, or press **Retry failed** while the reservation is
  `ACTIVE`. Each failed load counts one attempt, so a lasting outage stops the auto
  retries at `WIRING_RETRY_MAX_ATTEMPTS`; a manual retry still works after that.
- `recorded hop unresolvable: driver load failed: <ClassName>` (`DriverPackageError` when the
  package fails validation, else the class of the error that stopped its extraction): the package is
  broken (a corrupt archive, an archive past the extraction ceilings of 10,000 entries,
  100 MiB uncompressed, or the tar header ceilings in [DRIVERS.md](DRIVERS.md), a missing or unparseable `driver.py`, a missing required
  method). The load parses `driver.py` and never imports it, so a `driver.py` whose
  imports fail fails the driver call instead (`driver raised <ClassName>`). It is reported not retryable. Fix and re-upload the driver, then re-save the
  fork wiring. The execution log line `Wiring driver load failed for switch ...` carries
  the validation detail.

### A wiring row's last error ends in `started; its result is not recorded yet`

The text before it names the change: `connect`, `disconnect`, `join`, `removal from the VLAN`,
`route change`, `route replacement` (one that removes routes too), or `route removal`. HERD
writes the row just before it asks the switch, so an ordinary save makes such rows too, for the
seconds each call takes, and the Wiring tab reads `CONNECTING` or `DISCONNECTING` for them.

A row that still says so when its `claimed_until` has passed belongs to a pass that ended before
it recorded the answer: execution stopped or lost its database at that moment. What the switch
did is then not known. The next retry tick asks for the change again, whatever attempts the row
has, and records the answer; after the end of the reservation it removes the change instead. So
there is nothing to do, unless the row stays for longer than the claim (at the defaults 5 minutes
for a port pair or a removal from a VLAN, 7 for a join, and 5 from the last renewal for an L3
switch, whatever the number of its routes) and one `WIRING_RETRY_INTERVAL_SECONDS`: then look
whether the tick runs (`wiring_retry_tick` in execution's log).

A WARNING with action `l3_pin_claim_lost` says that a pass found another one driving the routes of
its switch and stopped: one of its driver calls, or the time up to its record, took longer than
the claim, for example because the host was suspended. The other pass, or the next save or retry,
finishes the switch, but the late call may have changed one route after that: compare the switch
with the topology. A row whose
last error is `another pass took the switch over; pending route removal` names the routes the
first pass had configured after that other pass had removed them all; the retry removes them.

An ERROR line with action `wiring_action_without_a_start` is a defect in HERD and names a driver
action that was refused because no row was written for it. The switch was not asked. Report it.

### The `wiring_retry_tick` log line shows `excluded_not_retryable` or `excluded_frozen` above zero

Meaning: the wiring ledgers hold `FAILED` rows under the attempts cap that the background
retry tick will never drive, and its selects leave them out (issue #1190). They repeat on
every tick because the tick does not change them. They no longer take up the tick's batch of
`WIRING_RETRY_BATCH_SIZE` rows per ledger, so they do not delay other rows. (Other selected rows
still can: any upstream read that fails during a layer's retry (the intent from cabling, the
switch or its template from inventory, and for L2 the fabric lookup), in either direction,
leaves the rows it covers unchanged with no attempt counted, so a batch of them delays newer
rows in its ledger until that service answers again. A build row whose intent cannot be read
is passed over on its own and shows as `still_failed` with no driver run. A failed switch,
template, or fabric read stops only the reservation it belongs to (issue #1204): that
reservation's rows of the layer, release rows included, stay unchanged and show as
`still_failed` and in `skipped_upstream` (a failed fabric read leaves only its joins so, and
its release rows are driven), the tick logs one warning with action
`wiring_retry_reservation_upstream_failed` naming the reservation, the layer, and the error's
class (look up the failing read in inventory's or cabling's own log), and every other
reservation in the batch is still driven. A known limit by decision, WIRE-RETRY-13.)

- `excluded_not_retryable`: rows whose reason starts with `recorded hop unresolvable` or
  `hop set is not a simple chain`. The saved wiring cannot be applied as recorded, so a
  driver retry would fail the same way. On an `ACTIVE` reservation, fix the cause (the
  switch, its template, or its driver package) and re-save the fork wiring; the Wiring tab
  reports these rows as not retryable. A row with one of the two reasons and nothing after
  it needs nothing else: the save that connects or drops its line settles it, and so does the
  end of the reservation (WIRE-RETRY-33). It stays after that only when the reservation has a
  run on the row's switch that names both its ports, or a connect or a disconnect there that a
  person started, whatever ports it names (a dry run counts too); check the row's two ports on
  the switch, and settle the row by hand once the reservation has ended. On an ended
  reservation no channel will retry the others: the tick leaves them out, a manual retry
  reports them `not_retryable`, and a fork re-save needs an `ACTIVE` reservation. A row
  that was going to RELEASE (`intended` is `RELEASED`) may mean the hardware was left
  connected: the disconnect never ran, and no retry channel will run it later. For a release
  row whose reason is a broken driver package
  (`recorded hop unresolvable: driver load failed: ...`) or a missing template of the
  row's own switch, an admin can drive it once the package or template is fixed:
  `POST /api/execution/reservations/{id}/wiring/redrive-pinned-releases` with an admin
  token (issue #1199). It answers 409 while the reservation's wiring is not frozen, drives
  only those rows, each in its release direction, and lists each one's outcome
  (`released`, `superseded`, `still_failed` when the package is still broken or the
  switch is now gone, or `in_progress` when another call is driving it); calling it again
  is safe. Every other pinned row, a switch that was not found in particular, is left
  for the hand check below, after which an admin settles the row once the reservation has
  ended ("Settling a wiring row by hand" in `docs/OPERATIONS.md`). The call drives the rows inside the request, so it can
  take minutes. Before re-driving a route row that was pinned long ago, read the
  switch's current routes: the re-drive removes the routes the row recorded and does
  not check whether another reservation has since configured the same prefix in the
  same table. Re-publishing the reservation's terminal
  event does not recover these rows either: the teardown pass reads `ACTIVE` rows and
  `FAILED` rows intended `ACTIVE` (on L1 and L2 only those with a retryable reason, since
  issue #1501), and of the `FAILED` rows intended `RELEASED` only an L2 row whose reason is,
  or ends with, `pending removal from its number` (`_teardown_from_ledgers`). Read the
  row with
  `GET /api/reservations/{id}/wiring-status` (any status, owner or admin), which lists each
  row's switch, and its ports for L1 and L2. For a reason such as a missing template or `driver load failed:
  DriverPackageError` the switch is still in inventory: check on the switch whether the
  row's ports are still cross-connected (L1), still in the VLAN (L2), or whether its routes
  are still installed (L3), and remove them by hand. On an L2 row the
  reason can be followed by a semicolon and `the port's join on this VLAN allocation landed
  or may have landed; pending removal from its number` (`docs/OPERATIONS.md`): read the part
  before it. A reason that ends in `switch <id>
  not found` and does not contain `template for` means inventory answered 404 for the
  switch: it is gone from inventory. A reason that contains `template for` (it ends in
  `template for switch <id> not found`, or `template for L2 switch` or `L3 switch`)
  means inventory answered 404 for the switch's template, and the switch itself is still
  there. If that hardware still exists, check it the same way. Since issue #1203 no
  other answer pins a row this way. A 401 or 403 from inventory, most often an
  `INTERNAL_API_TOKEN` rotation (every service must hold the new value, or
  service-to-service calls answer 403 until they do), or any other answer that is not a
  200 carrying a JSON object or a 404, is transient: the event is NAKed with backoff and
  the ACTIVE rows keep their status, attempts, and reason (a `FAILED` row intended
  `ACTIVE` is the exception: teardown parks it intended `RELEASED` before it reads the
  switch, issue #1001 for L3 pins and #1501 for L1 and L2 rows with a retryable reason,
  and the retry tick finishes it: the teardown clears the hold its park wrote as it
  gives up, so the next tick can take the row; only when the execution process died
  mid-teardown does the tick wait for the hold to expire: the teardown renews the
  holds of the rows it has not reached at the start of every switch, so they expire
  one switch's walk after the start of the switch it died on, 13 minutes at the
  defaults for a switch of one row and 88 minutes for a switch of 50 rows (an L3 pin 5
  minutes after the last renewal, whatever the number of its routes), and a manual retry reports such a row
  `in_progress` until then, issues #1814 and #1823). In a retry, the tick leaves the
  rows of a reservation whose apply hit the error unchanged and counts them in
  `skipped_upstream`; a build row whose endpoint read fails while the tick re-checks its
  intent reads back `still_failed` only, and a manual retry answers 503. An L3 row that
  stores no routes and whose switch's configured-routes read is refused also reads back
  `still_failed`, in the tick and in a manual retry, with every column unchanged (before
  issue #1216 it was released as having no routes). The rows are
  driven again once inventory answers, with two limits. The NAK window is bounded:
  after `NATS_MAX_DELIVER` (5) deliveries over the `NATS_NAK_BACKOFF_SECONDS` schedule
  (about 81 seconds at the defaults) the event is dead-lettered (`nats_dlq_exhausted`),
  and a teardown that ran out of deliveries leaves the switch's rows `ACTIVE` on the
  ended reservation until the dead-lettered terminal event is replayed (`DLQ has
  messages` below), which works because teardown reads `ACTIVE` rows. When execution
  holds the stale token while reservations already has the new one, reservations
  answers the corroboration check (`GET /internal/{id}`) with 403 before any inventory
  read; since issue #1215 that is transient too, so the event is NAKed on the same
  schedule (before, it was ACKed and dropped as `nats_event_unverified`, and the
  terminal event had to be re-published by hand). A row recorded with a `not found` reason before issue #1203 may still name a switch
  that exists, so look the switch up in inventory before you trust the reason. To
  confirm a rotation is the cause, look in `docker compose logs execution` for the
  `nats_message_nak` warning whose exception reads `TransientUpstreamError: fetch device
  <id>: upstream 403` (or `fetch template <id>: upstream 401`, `verify reservation
  event: upstream 403`, `fetch latest config for device <id>: upstream 403`). On a
  version before issue #1215, look for `nats_event_unverified` with reason `unexpected
  status 403` instead. Then put the same value in every
  service: `make up` on a dev stack or `make prod` on a production host recreates the
  containers whose environment changed (a plain restart keeps the old environment), and
  on a stack whose configuration was saved in the config UI, `INTERNAL_API_TOKEN` is
  read from that `config.json`, not from `.env`, so change it in the config UI.
- `excluded_frozen`: build-direction rows of reservations that have ended. A connection
  is never built for an ended reservation, so these rows stay as they are. A build that
  did not confirm may still have landed (a driver call that timed out); since issue #1501
  the teardown removes what such a row may have left, except on a row another retry pass
  held while the teardown ran and whose holder ended without recording a pending release,
  such as a process that died (WIRE-TEARDOWN-6 in
  `docs/specs/provisioning-and-wiring.md`). For such a row, check the switch as described
  for `excluded_not_retryable` above, and then settle it by hand.

`null` in place of a number means the count could not be read on that tick; the execution
log carries a warning with the cause, and the tick still retried what it selected.

### Log action `wiring_frozen_unsettled`

Meaning: one or more reservations ended at least an hour ago (their wiring was frozen
then), or ended before the upgrade that added the freeze time (named from the first tick
after it), and still hold wiring rows that are not `RELEASED` (issue #1501). The line lists up
to ten reservation ids in `reservation_ids`, newest freeze first (a reservation that has
just crossed the hour comes first, those frozen before the upgrade that added the freeze
time come last), with the total in `reservations` and the rows per ledger in `l1_rows`
(cross-connects), `l2_rows` (VLAN memberships), `l2_allocation_rows` (VLAN numbers still
allocated), and `l3_rows` (route sets). A new line is logged when the set or its counts
change (the total, a ledger's rows, or the listed ids), and at most once an hour
otherwise, until every such row is `RELEASED`. That is per replica that runs the retry
tick, and a restart of execution logs the line again on its first tick, because the
record of the last line is kept in the process. The tick reports these rows and never
drives them for the warning. What owes a switch nothing is settled earlier in the same tick,
a batch at a time, and is then not counted: an allocation that no row names is released, and a
Layer 1 hop that no switch was asked to connect or a join that was given no number is
settled (WIRE-RETRY-33). The switch may still carry what the row names: a
cross-connect, a port in the VLAN, the VLAN definition, or routes, which the next
reservation of that switch would inherit. `frozen_unsettled_reservations` on the
`wiring_retry_tick` line is the same count on every tick, `null` when it could not be
read.

The hour is past the teardown and the retry window for a reservation's own rows at the
default settings (`WIRING_RETRY_MAX_ATTEMPTS` 10 at `WIRING_RETRY_INTERVAL_SECONDS` 60).
A backlog larger than `WIRING_RETRY_BATCH_SIZE`, slow drives, or a raised interval or cap
can keep a release retrying past it, so a listed reservation can hold rows the tick is
still retrying (step 2 below).

What to do, for each listed reservation:

1. Read its rows with `GET /api/reservations/{id}/wiring-status` (owner or admin), which
   lists every L1, L2, and L3 row with its switch, ports, status, intended direction,
   attempts, and reason. VLAN allocations are not in that answer; read them in
   `docker compose exec postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"` (under
   `make prod` add `-f docker-compose.yml` after `docker compose`):

   ```sql
   SELECT id, vlan_id, status, defined_switch_ids, created_switch_ids
   FROM execution.vlan_assignments
   WHERE reservation_id = '<id>' AND status <> 'RELEASED';
   ```

2. A `FAILED` row intended `RELEASED` whose reason is retryable and whose attempts are
   below `WIRING_RETRY_MAX_ATTEMPTS` is still being retried by the tick: find out why its
   removal fails (the execution log, the switch), and it settles once the removal
   succeeds. At or past the cap, retry it by hand with
   `POST /api/reservations/{id}/wiring/retry` (owner or admin; the reservations service
   allows it on an ended reservation, while the Wiring tab shows its Retry button only
   on an `ACTIVE` one): a manual retry ignores the cap and, on an ended reservation,
   drives the release rows and reports the build rows `frozen` (WIRE-RETRY-3). The
   VLAN allocation such a row names stays `ACTIVE` until then and is released by the same
   pass ("VLAN numbers held by a failed membership" in `docs/OPERATIONS.md`). A
   release row whose reason is a broken driver package or a missing template is the admin
   re-drive's (`excluded_not_retryable` above).
3. Every other row (a `FAILED` row intended `ACTIVE`, an `ACTIVE` row, a pinned row of a
   switch that is gone) is driven by no HERD channel. Check
   the switch by hand, as described for `excluded_not_retryable` above: whether the
   row's ports are still cross-connected (L1), still in the VLAN (L2), whether the VLAN is
   still defined on the switches the allocation lists, or whether the routes are still
   installed (L3), and remove what is left. Then an admin settles each `FAILED` row by
   hand: `POST /api/execution/reservations/{id}/wiring/{layer}/{row id}/settle`, described in
   "Settling a wiring row by hand" in `docs/OPERATIONS.md`. The row becomes `RELEASED`, the
   VLAN allocation no other row names is released with it, and the line stops counting them.
   An `ACTIVE` row is not settled this way: its teardown never completed, so replay the
   reservation's terminal event ("DLQ has messages" below). An `ACTIVE` allocation that no
   row names asks nothing of you: the retry tick releases it, at most
   `WIRING_RETRY_BATCH_SIZE` of them a tick. One that stays is the sign of a failing tick: look
   for the action `wiring_ended_reservation_check_failed`, whose `error_class` names the error,
   and check that a replica runs the tick (`WIRING_RETRY_ENABLED`).

The line does not cover everything an ended reservation can leave behind: a row that
reads `RELEASED` while the device still holds a route added after the release was
planned (issue #1481), and a VLAN definition left on a switch under a released
allocation (`vlan_delete_unjudged` and `vlan_delete_upstream_failed` above), are not in
it. See WIRE-RETRY-25 and section 13 of `docs/specs/provisioning-and-wiring.md`.

### Log action `dynamic_instance_keyed_destroy_failed`

Meaning: a reservation with a dynamic instance ended, and the instance's ledger row had
no `instance_ref` (its `create_instance` failed, timed out, or lost its process before it
reported one, so the create may still have left a VM behind). Teardown ran the KEYED
destroy, `destroy_instance(instance_ref=None)` with `HERD_request_id` in the context, and
it did not succeed. The ledger row stays `CREATING` (or `ACTIVE`) as a "may still exist"
record instead of being retired, and the event is acknowledged. The log line carries
`request_id`, `reservation_id`, `ledger_status`, and a fixed `reason`:

- `destroy_failed`: the recipe returned `{"success": false}` or raised. Most often a
  recipe written before issue #937 that requires an `instance_ref`; the destroy
  ExecutionRun row for the reservation (`GET /api/execution/runs?reservation_id=...`)
  shows the exception class, e.g. `driver raised AttributeError`, and records
  `method_kwargs` `{"instance_ref": null}`.
- `login_failed`: the recipe could not log in to the hypervisor: `login` raised, or
  returned `{"success": false}` (the login run row is `FAILED`; issue #1027).
- `recipe_load_failed`: the recipe package is broken and can never load as uploaded. A
  package that merely could not be DOWNLOADED (inventory or package storage briefly
  unreachable on a replica with no cached copy) is not logged here: teardown NAKs the
  terminal event so it is redelivered and the destroy runs then (issue #1029).
- `recipe_config_missing`: the template, hypervisor, or secret is gone. The template read means gone only on a 404 (any other non-200 NAKs, issue #1203). The hypervisor and secret reads still mean gone on any non-200 below 500 except a 401 or 403: since issue #1216 a token refusal during an `INTERNAL_API_TOKEN` rotation NAKs the terminal event with the row unchanged, and the redelivery destroys the instance once the read is answered. A 200 whose body execution cannot read NAKs the event as well (issue #2032). On a version before issue #1216 a 401 or 403 on the hypervisor or secret read also landed here, so look the template's hypervisor and its secret up before you trust the reason on an older row.

Find the affected rows and log lines:

```bash
docker compose logs execution | grep dynamic_instance_keyed_destroy_failed
docker compose exec postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \
  "SELECT request_id, reservation_id, status, hypervisor_id, created_at
     FROM execution.dynamic_instances
    WHERE instance_ref IS NULL AND status <> 'DESTROYED';"
```

Find the instance: the Hypervisor contract requires `create_instance` to name the
instance from `HERD_request_id` (see [DRIVERS.md](DRIVERS.md), Determinism contract), so
search the hypervisor named by `hypervisor_id` for the name the recipe derives from the
row's `request_id` (the recipe source shows the derivation; the checked-in mock uses
`mock-vm-<request_id>`). Delete it by hand if it exists.

Then fix the cause (upgrade the recipe so it accepts `instance_ref=None` and resolves the
instance by its derived name, or restore the missing config) and retry the teardown by
re-publishing the reservation's terminal event. The original payload stays in the
reservations outbox for 7 days after publish. Two ids matter, and they are handled
differently:

- Keep the payload's `event_id` unchanged. Notifications and integration's webhook
  consumer key their dedupe on it, so the replay adds no second bell entry and no second
  webhook delivery. Execution does not skip a terminal event it has seen before (its
  dedupe key only skips driver actions that already succeeded, and the dynamic teardown
  records none for a failed destroy), so it runs teardown, and the keyed destroy, again.
  This is the opposite of the issue #611 advice for test publishes, which want a fresh
  `event_id` precisely so the consumers do NOT dedupe them.
- Give the message a FRESH `Nats-Msg-Id` header. JetStream drops a publish whose
  `Nats-Msg-Id` it saw within the stream's duplicate window (the default 2 minutes; HERD
  sets none), and the outbox relay used the `event_id` as the original message id, so
  reusing it can be swallowed by the broker. The `{{ID}}` template below generates a
  unique id per publish.

Before replaying, check that no newer reservation holds the reservation's instance
devices. The reservations service releases an instance device to `AVAILABLE` when the
reservation ends, independently of execution's teardown, so the device can be booked
again in the meantime, and the teardown a replay drives deletes the device through
inventory's internal delete, which checks no reservation. For each ledger row of the
reservation that has a `device_id`, list the live reservations holding that device:

```bash
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \
  "SELECT r.id, r.status FROM reservations.reservations r
     JOIN reservations.reservation_devices d ON d.reservation_id = r.id
    WHERE d.device_id = '<device_id>'
      AND r.status IN ('PENDING', 'PENDING_PROVISION', 'ACTIVE');"
```

If any row comes back, do not replay; destroy the instance by hand instead.

The `nats:2.10.29-alpine` service image ships only `nats-server`, no `nats` CLI, so publish
from a one-off `natsio/nats-box` container on the stack's network
(`<compose project>_herd-net`, for example `herd-public_herd-net`):

```bash
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA -c \
  "SELECT subject FROM reservations.outbox
    WHERE payload->>'reservation_id' = '<reservation_id>'
      AND subject IN ('herd.reservations.cancelled', 'herd.reservations.completed',
                      'herd.reservations.failed')
    ORDER BY created_at DESC LIMIT 1;"
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA -c \
  "SELECT payload::text FROM reservations.outbox
    WHERE payload->>'reservation_id' = '<reservation_id>' AND subject = '<subject>'
    ORDER BY created_at DESC LIMIT 1;" > event.json
docker run -i --rm --network <compose project>_herd-net natsio/nats-box:0.14.5 \
  nats --server nats://nats:4222 pub -H 'Nats-Msg-Id:{{ID}}' '<subject>' --force-stdin \
  < event.json
```

If the outbox row has been pruned, there is no faithful payload to replay; delete the
instance by hand as above and leave the row as the record that it existed. A row the keyed
destroy retires shows `status = 'DESTROYED'`. Nothing retries a failed keyed destroy on a
timer: only a redelivery of the terminal event (the consumer NAKed it for a transient
error) or such a re-publish runs teardown again.

### Dynamic reservations fail without any `create_instance` run during a reservations outage

Since issue #937 the execution consumer corroborates `reservation.provision_requested`
against reservations (`GET /internal/{id}` must report `PENDING_PROVISION`) before it
creates anything. While reservations is unreachable or answering 5xx, that check NAKs the
event on the `NATS_NAK_BACKOFF_SECONDS` schedule; an outage that outlasts the five
deliveries (`max_deliver`; the four delays in between total about 81 seconds at the
default `1,5,15,60,120`) dead-letters the event on `herd.reservations.dlq.execution`, and
the best-effort failure callback is lost with reservations still down. The reservation
then sits in `PENDING_PROVISION` until the provision timeout (`PROVISION_TIMEOUT_SECONDS`,
default 900) fails it. No ledger row and
no instance exist, so there is nothing to tear down. Rebook after reservations recovers,
or replay the dead-lettered event before the timeout fires (`DLQ has messages` below).

### A dynamic reservation with a broken recipe retries five times before it fails

A recipe package that fails the load's checks (a corrupt archive, an unparseable
`driver.py`, no `Driver` class, a missing required method) dead-letters the
`provision_requested` event on its first delivery and fails the reservation at once
(issue #279). The load parses `driver.py` and never runs it (issue #1114), so a recipe
whose top-level code raises, most often an import of a module the sandbox does not
have, passes the load and fails its first sandboxed `login` instead: the `login`
ExecutionRun row is `FAILED` with `driver raised ModuleNotFoundError` (or the class that
was raised), the event is NAK'd like any failed login, and the reservation fails only
when the fifth delivery is dead-lettered (`nats_dlq_exhausted`, about 81 seconds at the
default `NATS_NAK_BACKOFF_SECONDS`), with five `login` runs recorded. Fix the recipe's
imports and re-upload it.

### Log action `dynamic_instance_device_delete_failed`

Meaning: teardown destroyed a dynamic instance on the hypervisor, but inventory refused
to delete the instance's device with a 4xx other than 404 (most often 409 `device_in_use`
or `device_cabled`). The ledger row stays `ACTIVE` (or `CREATING`) on purpose: retiring it
would leave the device with no record. The log line carries `request_id`,
`reservation_id`, `device_id`, and `ledger_status`. Remove the cause (delete the device's
cables, release the reservation that holds it), then re-publish the reservation's terminal
event as described under `dynamic_instance_keyed_destroy_failed`: `destroy_instance` is
idempotent by contract, so the replay destroys nothing twice and deletes the device. A
5xx on the same delete is not logged here; it NAKs the event and is retried.

### Log action `dynamic_instance_unrecorded_device`

Meaning: a teardown found a device in inventory that the instance's ledger row did not name:
the create had stopped after inventory stored the device and before execution recorded it (a
restart, a lost connection). Nothing to do: the row names the device now (`recorded` is true),
and the same teardown deletes it once the instance is destroyed. If it cannot destroy the
instance, the lines above say what to do. `recorded` is false when another teardown retired the
row meanwhile; it has dealt with the device.

### An instance device is left from before this was so

Before issue #2674 such a device stayed in inventory, `RESERVED`, with no reservation and no
instance, and its template refused to be deleted or to change its driver or hypervisor. The
upgrade does not remove devices that were left behind. To list them:

```bash
docker compose exec -T postgres psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \
  "SELECT d.id, d.name, d.status, t.name AS template, i.reservation_id
     FROM inventory.devices d
     JOIN inventory.device_templates t ON t.id = d.template_id
     JOIN execution.dynamic_instances i ON i.request_id = d.request_id
    WHERE i.status = 'DESTROYED';"
```

Each is a device whose instance HERD has destroyed. Delete it as an administrator on its
inventory page (or `DELETE /api/inventory/devices/<id>`), which refuses a device that a live
reservation holds or a connection names. Run it while no reservation with instances is
ending: a teardown under way deletes its device just before it marks the row.

### Log action `dynamic_instance_compensation_device_left`

Meaning: a create lost its ledger row to a concurrent teardown after it had already
materialized the instance's device. The create destroyed its instance (see
`dynamic_instance_compensated` or `dynamic_instance_compensation_failed` on the same
request), but inventory refused or failed the device delete, so the device named in
`device_id` is left in inventory with no ledger row and nothing will retry it (a NAK
would be refused, the reservation has ended). Check that no live reservation holds the
device (the query under `dynamic_instance_keyed_destroy_failed`), then delete it through
inventory as an admin (`DELETE /api/inventory/devices/<device_id>`).

### Log action `dynamic_instance_create_skipped_reservation_ended`

Meaning: execution was creating a reservation's dynamic instances, and before one of
them started its recipe the reservation had left `PENDING_PROVISION` (cancelled or
failed while provisioning ran; issue #1028). No instance and no device were created for
that request. Its ledger row stays `CREATING` with no `instance_ref`, the same
may-still-exist record a failed create leaves. If the reservation's teardown ran after
that row was written it has already retired it; otherwise the row is inert, and a
re-publish of the terminal event retires it with a keyed destroy that finds nothing.

## NATS and inter-service events

### Reservation created but L1/L2 operations didn't run

The execution service consumes `herd.reservations.*` events from NATS JetStream. If it missed your event:

- Check execution service logs for consumer errors.
- A poison message (invalid JSON, or JSON that is not an object) lands on the DLQ subject `herd.reservations.dlq.execution`; inspect with the `nats` CLI (see [OPERATIONS.md](OPERATIONS.md#inspecting-the-nats-dlq)).
- A failure no retry can change (for example a dynamic recipe whose template, hypervisor, or secret is missing, or whose package fails the load's checks) goes to the same DLQ on its first delivery, logged as `nats_dlq_permanent`.
- A transient handler failure gets NAK'd with an explicit delay from the `NATS_NAK_BACKOFF_SECONDS` schedule (issue #895; `1,5,15,60,120` seconds by default) and retried up to `max_deliver=5`. After that it also goes to DLQ.
- A log line with `"action": "nats_event_unverified"` means the event was acked WITHOUT running the handler: execution's consumer corroborates `reservation.created`/`.updated`/`.provision_requested`/`.cancelled`/`.completed`/`.failed`/`.wiring_changed` against reservations' own status for the row before acting on it (see ARCHITECTURE.md's Event-driven flows section), and this event's claim did not match. This is the expected, correct outcome for an event whose reservation moved on (or never existed) before the message was processed, not a bug; the log line's `reported_status` names what reservations actually had on file, and its `reason` is `status does not corroborate event` or, for a 404, `reservation not found`. Only those two outcomes ack an event unrun. Any other answer to the check (a 401 or 403 while the services hold different `INTERNAL_API_TOKEN` values during a rotation, a 409, a 422 for a malformed id, a 5xx, a 200 whose body cannot be read) or a transport error is transient since issue #1215: the event is NAKed with the backoff delay (`nats_message_nak`, exception `verify reservation event: upstream <status>`) and runs once reservations answers. During a rotation, put the same value in every service within the NAK window (five deliveries, about 81 seconds at the defaults); an event that outlasts it is dead-lettered (`nats_dlq_exhausted`) and can be replayed from the DLQ once every service holds the new value. On a version before issue #1215 a `reason` of `unexpected status 403` (or another non-200 below 500) meant the event was dropped unrun; re-publish a dropped terminal event to run its teardown.

### Notifications container is stuck in a crash loop on a fresh stack

Older releases showed `InvalidSchemaNameError: schema "notifications" does not exist` here when the database volume lacked the `notifications` schema. Since issue #2117 such a volume leaves Postgres unhealthy, and notifications, like every service that waits on Postgres, does not start at all; see "Postgres is unhealthy: a schema init.sql creates is missing" above, whose repair creates the missing schema and keeps the data.

### Reservation created but the bell didn't tick up

The notifications service consumes the same `herd.reservations.*` events on its own durable consumer. If the bell stays at zero:

- Make sure you're logged in as the reservation **owner**: reservation notifications go to the owner only, not to co-owners or ACL grantees. (`Device health changes` go to admins and to the owners of active reservations that hold the device.)
- Check **Settings** and confirm the relevant event (`Reservation confirmed`, `Reservation updated`, `Reservation cancelled`, `Reservation completed`, `Reservation expiring soon`, `Reservation failed`, `Wiring not set up`) is still checked and **Show in-app notifications** is on.
- The notifications consumer has its own DLQ subject at `herd.reservations.dlq.notifications` (independent from execution's DLQ). Poison messages or exhausted retries land there; see [OPERATIONS.md](OPERATIONS.md#inspecting-the-nats-dlq).
- If user-profile is down or misconfigured (missing `INTERNAL_API_TOKEN` match), the consumer fails open and still delivers notifications with defaults; verify user-profile's health endpoint returns 200 if prefs aren't being respected. A failed preferences, admin-list, or contact lookup is never cached, so the next event asks again once the upstream recovers (issue #1075).
- If the notifications service started while NATS was down, it logged `NATS connect failed (<class>); not running: notifications-consumer, notifications-health-consumer. The start is retried in this process ...` and keeps retrying in the background (1 second, doubling up to 60 seconds; issue #1350): once NATS is up it logs `NATS consumers started (reservations + health)` with no restart, and the events published meanwhile that are still within the stream's max age (`NATS_STREAM_MAX_AGE_SECONDS`, 7 days by default) are processed then (see [OPERATIONS.md](OPERATIONS.md#nats-is-down)). A `NATS consumer setup failed for durable ...` line means the broker answered but a consumer could not be set up; the line lists which consumers are not running, the setup of those is retried the same way, so they start once the cause is fixed, and they process every event published meanwhile that is still within the stream's max age. If no started line follows, the cause persists: the log holds one line per kind of failure, not one per retry, and while the start keeps failing a `NATS consumers still not running <n> seconds after the first failed start: <consumers>. The latest attempt failed (<class>); ...` reminder, five minutes or more apart, so the latest reminder says how long the consumers have been down even after the first lines have rotated out of the log. The NATS client's own `nats: encountered error` traceback is logged for the first connect's tries only (about six), not for the background retries.

### DLQ has messages

Inspect them, figure out why they failed, decide whether to replay or discard. Each DLQ message is a snapshot of the original event payload; replaying means publishing it back on its original subject (`herd.reservations.<event-type>`, `herd.health.status_changed` for a health event, or `herd.execution.activity` or `herd.inventory.activity` for a `device.activity` event). Check every DLQ subject, `herd.reservations.dlq.execution`, `herd.reservations.dlq.notifications`, `herd.reservations.dlq.integration`, `herd.health.dlq.notifications`, `herd.health.dlq.integration`, `herd.execution.dlq.reservations`, and `herd.inventory.dlq.reservations`, so you don't miss the part of the system you weren't looking for. See [OPERATIONS.md](OPERATIONS.md#inspecting-the-nats-dlq).

### DLQ messages disappeared after a rebuild

Expected under `make up` and the gate stack: JetStream state is ephemeral there by design and is lost on a container recreate. See [OPERATIONS.md](OPERATIONS.md#jetstream-durability) for what is and isn't durable, and what `make prod` does instead.

### Webhook registration answers `422 target_url must resolve to a public address`

The destination's host resolves to a non-public address (loopback, link-local,
private, shared address space, multicast, or unspecified), or does not resolve at
all. A receiver on the public internet needs a hostname that resolves publicly. An
internal receiver is admitted only when the operator names its hostname or a CIDR
containing its address in the integration service's `WEBHOOK_ALLOWED_HOSTS` (see
[ENV_VARS.md](ENV_VARS.md#integration-service)), then recreates the container.

### Webhook deliveries recorded `failed` with `destination not allowed`

The same rule runs before every delivery, so a subscription registered before the
rule existed, or whose host now resolves to a non-public address, is not sent to.
Nothing was POSTed and the delivery is not retried. Fix the destination (or the
allowlist) and the next event, or a republished one, is delivered normally. Other
`last_error` values are `upstream answered HTTP <status>` (the receiver answered
non-2xx) and `delivery failed (<ErrorClass>)` (no answer); the integration
service's log line for the delivery carries the full error text.

## Secrets service

### Secrets container restarts in a loop or exits at boot

By design: the secrets service refuses to start on missing, malformed, or
mismatched key material rather than serve secrets it cannot encrypt or
decrypt. `docker compose logs secrets` shows the exact `KekError`:

- "SECRETS_KEK is not set": add it to `.env` (base64-encoded 32 bytes; see
  `docs/ENV_VARS.md` for the generation one-liner). Under `make up` the dev
  override supplies a dev-only key, so this appears mostly under `make prod`.
- "not valid base64" or "must decode to exactly 32 bytes": the value is hex or
  truncated; regenerate with the documented python one-liner (not
  `openssl rand -hex`).
- "does not unwrap with SECRETS_KEK": the key changed since secrets were
  stored. Restore the original key, or set the old key as
  `SECRETS_KEK_PREVIOUS` and the new one as `SECRETS_KEK` to rotate (see
  OPERATIONS.md). If the original key is lost, stored secrets are
  unrecoverable by design; delete and recreate them.

### A secrets call answers 503 `Secret key material is unavailable to this service`

This replica cannot load or unwrap a stored key version: the version's row is missing
from the key table, or this replica's `SECRETS_KEK` differs from the one that wrapped it
(issue #1085). The log names the version under action `key_version_unavailable`. Give
every secrets replica the same `SECRETS_KEK` (and `SECRETS_KEK_PREVIOUS` during a KEK
rotation) and restart the one that differs. A replica needs no restart to see a data-key
rotation another replica ran: it loads the new version from the key table on first use.

### Key rotation answers 409 `Another key rotation committed first; nothing was changed. Retry.`

Two rotations collided on the next key version. Rotations are serialized by a Postgres
advisory lock, so this is rare; the refused one changed nothing, so run it again.

### Reveal returns 403 or 404 for a non-admin

Expected gating, not an outage: no grant on the secret returns 404, a `view`
grant returns metadata but 403 on `/value` (plaintext needs `manage`). See the
secrets matrix in [ROLES.md](ROLES.md).

### Reveal, update, or delete answers 409 `This secret is managed by the integration service; ...`

The secret is a webhook signing key, which the integration service manages
(`managed_by` is `integration` in `GET /api/secrets/secrets`). No admin route reveals,
replaces, or deletes it. Deleting the webhook (`DELETE /api/v1/webhooks/{id}`) removes
its key; to replace a key, delete the webhook and register it again.

### Log action `webhook_signing_key_orphaned`

A webhook registration stored its signing key, and then its subscription row could not
be written, or whether it was written could not be read. The key was kept. The log line
names the subscription id, the key's secret id and name, and the internal route that
removes it, and points here. The admin delete refuses the key with the managed 409
above; only the internal delete removes it.

1. As an admin, check the subscription: `GET /api/v1/webhooks/<subscription id>`. If it
   exists, keep the key: removing it fails every delivery to that subscription.
2. If the answer is 404, remove the key on the HERD host, inside the secrets container:
   the command below calls the service's internal delete,
   `DELETE /internal/secrets/<secret id>?managed_by=integration`, on the container's own
   port 8000, with the internal token the service itself reads (its settings, so a
   token saved on the config page counts as well as `INTERNAL_API_TOKEN`). Run it from
   the directory that holds the stack's `docker-compose.yml`, with the secret id from
   the log line in place of the placeholder:

   ```bash
   KEY_ID='<secret id from the log line>'
   docker compose exec -T secrets python - "$KEY_ID" <<'EOF'
   import sys

   import httpx
   from app.config import settings

   answer = httpx.delete(
       f"http://localhost:8000/internal/secrets/{sys.argv[1]}",
       params={"managed_by": "integration"},
       headers={"X-Internal-Token": settings.internal_api_token},
   )
   print(answer.status_code, answer.text)
   EOF
   ```

   It prints the status and the body. `204` removed the key: confirm that the secret
   named in the log line is gone from `GET /api/secrets/secrets` (as an admin).
   `404 {"detail":"Secret not found"}` means it was already gone. A 409 names its
   reason: `This secret is not managed by the calling service` is a key not marked as
   managed by integration, which the admin delete removes
   (`DELETE /api/secrets/secrets/<secret id>`); `secret_in_use` names the hypervisors
   that use the key, which keep it until they are pointed at another secret. A 503
   means inventory could not be asked whether a hypervisor uses the key; run it again.

A line from a release before the key was managed names only the secret; find its id by
name in `GET /api/secrets/secrets`, which lists managed secrets with their names and
`managed_by`.

### A webhook delete answers 503 `Secrets service unavailable`

The signing key's removal was not confirmed, so the subscription was kept (log action
`webhook_signing_key_delete_failed`, with a fixed reason). It is kept with
`delete_pending` true, shown as `Delete unfinished` on the Webhooks page: it receives no
event handled after the delete began and cannot be resumed, because its key may already
be gone (a timeout or a lost answer does not say whether the secrets service removed
it). A delivery that was already under way finishes, and is recorded `failed` with
`signing key not found` if the key is gone by then. Deleting it again finishes the
delete once the secrets service answers. Besides an unreachable
secrets service or inventory (the secrets delete asks inventory whether a hypervisor
uses the key), two reasons are upgrade states:

- `HTTP 404, not the secrets not-found answer`: the secrets service runs a release
  without the internal delete. Upgrade it (and run `make migrate-secrets`), then delete
  again.
- `HTTP 409, not managed here`: the key's secret is not marked as managed by
  integration (a row changed by hand, or created by an admin while an older release
  ran after a downgrade). Delete that secret with the admin delete
  (`DELETE /api/secrets/secrets/<secret id>`), then delete the webhook again; the
  secrets service then answers `Secret not found`, which counts as removed.

### A webhook delete answers 409, the signing key is in use

The toast reads `The signing key of this subscription is the credential of at least one
hypervisor in inventory; point each such hypervisor at another secret or delete it, then
delete the subscription again` (log action `webhook_signing_key_in_use`). What holds the
key is a hypervisor in inventory whose credential secret is the webhook's signing key:
the secret named `webhook-signing-key-<webhook id>`. A hypervisor can no longer be
pointed at a signing key, so this is one pointed at it before signing keys became
service-managed, saved by an inventory still running an older release during that
upgrade, saved while an older release ran after a downgrade (the secrets downgrade drops
the mark and the next upgrade sets it again), or a row changed by hand. The secrets service refuses to remove a secret a hypervisor references, and
no secrets route releases it. The answer says a hypervisor holds the key but names none,
so find them by the steps below.

The delete has begun, so the webhook stays on the Webhooks page as `Delete unfinished`:
it receives no event handled after the delete began and cannot be resumed. Deleting it
again keeps answering this 409 until the hypervisor lets go of the key.

1. Find the hypervisors that use the key. On the Administration, Hypervisors page, the
   Secret column shows the name `webhook-signing-key-<webhook id>` for each of them. By
   the API: find the secret's id by that name in `GET /api/secrets/secrets` (as an
   admin; it lists managed secrets with their names and `managed_by`), then look for
   that id as `secret_id` in `GET /api/inventory/hypervisors`.
2. Point each one at another secret: Edit on the Hypervisors page, where the Secret
   field shows the key as managed by integration; select another secret and save (or
   `PUT /api/inventory/hypervisors/<id>` with `{"secret_id": "<another secret id>"}`).
   A hypervisor no longer needed can be deleted instead.
3. Delete the webhook again. With nothing referencing the key the secrets service
   removes it, and the webhook goes.

## Migrations and database volumes

### `make migrate` fails with "already exists", or a route 500s on a column that is in the code

Symptom: `make migrate` (or `make migrate-<svc>`) aborts almost immediately with a
`DuplicateObject` / `already exists` error such as `type "role" already exists` or
`relation "..." already exists`; and/or a route 500s referencing a column that is present
in the models and migrations but missing from the running database (the #32
`device_templates.hypervisor_id` case is the worked example).

Root cause: on a fresh volume each service creates its tables at startup with SQLAlchemy
`create_all`. On a long-lived
volume from a release before v0.1.0, `create_all` never wrote an `alembic_version` row, so the
schema is unmanaged. Two consequences: `create_all` cannot ALTER an existing table to add
a newly merged column, so the column is silently absent and the route 500s; and each
service's Alembic chain runs from base against objects that already exist, so
`make migrate` fails on the first `CREATE` it re-attempts and cannot repair the gap.

Going forward, a service that creates a genuinely fresh schema now stamps the Alembic head
at startup, so a later `make migrate` applies only new increments. A schema created by the
old unstamped `create_all` cannot be safely stamped after the fact (stamping head would
falsely claim every merged migration is applied and keep hiding the missing column), so on
such a volume the service logs a loud startup warning naming this fix. The fix for an
already-broken dev volume is to recreate it:

```bash
make down
docker compose down -v   # drops the postgres (and other) volumes; dev data is disposable
make up
```

The stack comes back with fresh, stamped schemas. This discards local dev data by design;
for a stack whose data you need, apply the missing migration by hand instead
(`docker compose exec <svc> alembic stamp <the revision before the new one>` then
`alembic upgrade head`, matching the service's own chain). `make prod` runs the same startup
code, so a production volume that old shows the same warning: never recreate that one, stamp and
upgrade it.

## E2E / testing

### A stack test target stops with `Test dependencies are not installed (pytest-asyncio is missing): run make install first.`

`make test-contract`, `test-integration`, `test-e2e`, `test-smoke`, and the other stack suites need the test extras that only `make install` (`uv sync --all-extras`) installs; `make seed`'s `uv run` installs the default groups only. Run `make install`, then the target again. Before issue #2116 the same cause showed up as a pytest `INTERNALERROR` ending in `PytestConfigWarning: Unknown config option: asyncio_mode`.

### A stack suite stops with `This tests/<suite> run is not aimed at one stack, so it stopped before any test`

The addresses the run was given (`HERD_BASE_URL`, `NATS_URL_HOST`, `E2E_HOST_BASE_URL`, `SELENIUM_HUB`, locust's `--host`) belong to different stacks, or an extra stack's address was given without its `COMPOSE_PROJECT_NAME`; an address left out counts as the default stack's. The message names each one and the make target that sets them together: run that target, with `STACK=` and `STACK_PORT_BASE=` for an extra stack. There is no switch that turns the check off ([TESTING.md](specs/TESTING.md#running-stack-suites-against-an-extra-stack)).

### Playwright exits 127 with `libatomic.so.1: cannot open shared object file`

Playwright's CLI runs on the Node.js it bundles, and that binary needs `libatomic.so.1`. On a host without it (reported on the Ubuntu 24.04 server cloud image, issue #2116) every Playwright command stops before it starts, `uv run playwright install --with-deps chromium` included (its own Ubuntu 24.04 package list names `libatomic1`, but it cannot run to install it). Install it by hand, then let Playwright install the rest:

```bash
sudo apt-get install -y libatomic1
uv run playwright install --with-deps chromium
```

`make test-e2e` and `make test-smoke` print this hint themselves when the install exits 127 (issue #2116). GitHub's Ubuntu runners already have the library, so CI never sees it.

### An e2e test failed in a gate run and the output is gone

`pytest tests/e2e/` prints its usual failure output, but a gate run (`make everything`,
`make master`, or a standalone `make test-e2e`/`make test-e2e-seeded`) can end that
session before you get a chance to read the scrollback, and `.pytest_cache/v/cache/lastfailed`
records only the failing nodeid, nothing else.

`tests/e2e/conftest.py` writes durable failure artifacts to disk for any e2e test that
fails during its call phase, keyed by the test's sanitized nodeid, under
`HERD_E2E_ARTIFACT_DIR` (default `<tempdir>/herd-e2e-artifacts`, e.g.
`/tmp/herd-e2e-artifacts` on Linux; see `docs/ENV_VARS.md`). A test that fails during its
setup phase (a fixture raised, such as a login timeout) gets the same files under the same
name prefixed `setup-`; when no page or driver existed yet, that directory holds only the
traceback, an empty console log, and a meta.txt saying so (`docs/specs/TESTING.md` has
the lookup order). Each failing test gets its own subdirectory containing:

- `screenshot.png`: full-page screenshot at the moment of failure.
- `page.html`: the DOM at the moment of failure, with the value of every password input
  replaced by `[redacted]`.
- `console.log`: browser console messages. Selenium sessions ask for the browser log and
  the hook reads it with the getLog command; if the Grid refuses that, meta.txt carries a
  `console:` line with the error.
- `traceback.txt`: the pytest failure traceback.
- `meta.txt`: the page URL and a UTC timestamp, plus any capture-step failures (e.g. a
  screenshot that itself timed out).

A test that opens several browser contexts through the `pw_contexts` fixture (the
two-session port-conflict test) gets one directory per open page, suffixed `[page<n>]`.
A rerun of the same test overwrites its directory rather than accumulating stale copies.
Nothing is written for a passing test. The pytest output itself also gets an
"e2e failure artifacts" section naming the directory and files written, and the end of
run prints a summary block listing every artifact directory from that session (after the
existing `HERD_E2E_REQUIRE_NO_SKIP` skip-gate report, when that gate is also active; see
`Makefile`'s `_test-e2e-run` and `tests/e2e/conftest.py`). If artifacts are missing, check
that `HERD_E2E_ARTIFACT_DIR` (or its default) points somewhere writable and wasn't cleaned
up between the failing run and when you looked.

In the nightly GitHub Actions workflow, `HERD_E2E_ARTIFACT_DIR` is pointed into the job
workspace, so any files written there upload as part of the `nightly-failure-artifacts`
run artifact (7-day retention) alongside the compose diagnostics; a nightly e2e failure's
screenshots, page HTML, console logs, and tracebacks are downloadable from the run's
Actions page, not just the local `<tempdir>/herd-e2e-artifacts` default.

### NOS lab: every FRR save fails with `Can't open configuration file /etc/frr/staticd.conf.XXXXXX.`

The frr_mgmt live tests (`make nos-test-dialect`) report `success: False` with that error
for any change that has to be saved, while the change itself applied, and the host's
kernel log has `apparmor="DENIED" operation="mknod" profile="staticd"`. The host loads
an enforcing AppArmor profile for FRR's staticd (Ubuntu 26.04 does, including GitHub's
`ubuntu-latest` runner), and the FRR lab node was started unconfined, so that profile
attached to the node's own staticd. The checked-in compose file runs the node under
`apparmor=docker-default` to prevent exactly this. Check with
`docker exec nos-test-frr sh -c 'cat /proc/$(pidof staticd)/attr/current'`:
`staticd (enforce)` means the node predates the option or was started from an edited
compose file; `make nos-reset` recreates it. `docs/NOS_LAB.md` ("The two nodes") has the
mechanism.

### NOS lab: every FRR test fails at setup with `lab zebra is down`

The FRR node answers SSH but its zebra daemon does not: `docker exec nos-test-frr vtysh -c
'show ip route summary'` printed `zebra is not running`. staticd may still accept routes,
but nothing installs them, so the suites stop before any route assertion. zebra's own log
is `/var/log/frr/zebra.log` in the node (`docker exec nos-test-frr cat
/var/log/frr/zebra.log`, or `make _collect-nos-lab-diagnostics`, which also copies
staticd's log, the node's process list, and the host's kernel log); the container log
(`make nos-logs`) holds watchfrr's `zebra state -> down` line. watchfrr restarts a dead
zebra about 60 s after it exits. The node's health does not always show it: Docker turns
a healthy node unhealthy only after `retries: 30` consecutive failed probes `interval: 3s`
apart (infra/nos-test/docker-compose.yml), about 90 s, so a zebra that dies after the node
was healthy and comes back within the minute never shows as unhealthy, and a zebra lost at
boot leaves the node `starting` until the restart. `make nos-reset` reboots the lab.
`could not ask the lab's zebra whether it is up` means the probe itself failed (no
`docker`, no such container, a timeout), not that zebra is down. `docs/NOS_LAB.md`
("The FRR node's health and daemon logs") has the detail.

## Logs and where to look

- **Global tail**: `make logs` (every container of the stack that is running: the dev stack, or the gate stack a `make everything` left serving; `make logs SERVICE=<service>` for one).
- **Per service shell**: `make shell-<service>` (auth, inventory, reservations, cabling, acl, execution, user-profile, notifications, ai-orchestrator, integration, secrets). Config has none: use `docker compose exec config bash`.
- **Structured fields to grep for**:
  - `action=reservation_create` / `reservation_provision_failed` (reservations)
  - `action=nats_poison_message` / `nats_dlq_exhausted` / `nats_message_nak` (execution, notifications, integration, reservations); `nats_dlq_permanent` (execution, reservations for a `device.activity` event the contract refuses, and notifications after a `notification_refused_by_database` line, issue #1822)
  - `action=notification_delivered` / `notification_opted_out` / `prefs_fetch_failed` (notifications)
  - `action=device_group_create` / `device_group_add_devices` (inventory)
  - `method=POST path=/api/...` / `status_code=5xx` (middleware access log)

Every backend service but config emits JSON logs. Pipe them through `jq` for readable output, without the container prefix compose adds and skipping any line that is not JSON:
```bash
docker compose logs reservations --no-log-prefix | jq -R 'fromjson? | select(.level=="ERROR")'
```

## Still stuck?

Open an issue with:

- The exact error message (and its HTTP status if it's an API error).
- A snippet of the relevant service's logs around the time of the failure.
- Which role the user has.
- What they were trying to do.

For feature questions, check the [USER_GUIDE.md](USER_GUIDE.md) glossary first.
