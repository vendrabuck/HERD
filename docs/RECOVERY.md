# Recovery note

How to get HERD running again on a new machine. Print this page. The detail behind each
step is in [OPERATIONS.md](OPERATIONS.md#backup-and-restore).

## You need two things

1. **The latest backup folder**, kept on a different machine.
2. **The `.env` file**, kept in a password manager, apart from the backups. It holds
   `SECRETS_KEK`. Without that key the stored device credentials are gone for good and the
   secrets service does not start.

## Backing up (weekly, and before every upgrade)

Run from the HERD folder with the stack up and nobody uploading a driver. Paste the first
line in each new terminal. If you start HERD with `make up`, leave out
`-f docker-compose.yml`.

```bash
dc() { docker compose -f docker-compose.yml "$@"; }

B=~/herd-backups/$(date +%Y%m%d-%H%M); mkdir -p "$B"; chmod 700 ~/herd-backups
dc exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$B/herd.sql"
tail -n 10 "$B/herd.sql" | grep 'database dump complete'    # no output: the backup is bad
dc cp config:/data/herd-config "$B/config"
dc cp inventory:/data/drivers "$B/drivers"
cp -R infra/traefik/certs "$B/certs"
git rev-parse HEAD > "$B/release"
```

Copy the folder to another machine. Treat it as a password: it holds sign-in keys. Push
your commits to GitHub, or the release named in it cannot be fetched. If driver files are
in MinIO, back up that bucket instead of `drivers`. Save `.env` again whenever it changes.

## Restoring

**Turn the old machine off first.** Two copies of HERD would both drive the same switches.
Install Docker with Compose, and `git`. Run one line at a time, and stop
at the first error.

```bash
git clone https://github.com/vendrabuck/HERD.git && cd HERD
B=~/herd-backups/YYYYMMDD-HHMM                  # your backup folder
dc() { docker compose -f docker-compose.yml "$@"; }
git checkout "$(cat "$B/release")"
cp /path/to/saved.env .env
cp -R "$B/certs/." infra/traefik/certs/

# Files (the first line builds everything: allow 15 minutes)
dc up --no-start --build
dc cp "$B/config/." config:/data/herd-config/
dc cp "$B/drivers/." inventory:/data/drivers/
dc run --rm --no-deps --user root config chown -R appuser:appuser /data/herd-config
dc run --rm --no-deps --user root inventory chown -R appuser:appuser /data/drivers

# Database (the second line DELETES any database already on this machine)
dc up -d --wait postgres
dc exec -T postgres sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d template1 -c "DROP DATABASE IF EXISTS \"$POSTGRES_DB\" WITH (FORCE)" -c "CREATE DATABASE \"$POSTGRES_DB\""'
dc exec -T postgres sh -c 'psql -q -v ON_ERROR_STOP=1 --single-transaction -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f -' < "$B/herd.sql"
dc exec -T postgres sh -c 'psql -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f /docker-entrypoint-initdb.d/init.sql'

# Start
dc up -d --wait
```

If a database line fails, do not start the stack. Fix the cause and repeat from the
`DROP DATABASE` line.

## Check it worked

1. `dc ps` shows every service up, and you can sign in with your usual account.
2. Open one stored secret and download one driver.
3. **Walk the equipment.** The restore brings back HERD's records, not the switches.
   Anything wired since the backup is still wired, and HERD does not know about it.

## If it does not start

- Secrets keeps restarting: `SECRETS_KEK` in `.env` is not the one the backup was made with.
- Anything else: `dc logs --tail 50 <service>`, then [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

## Rehearse it

Twice a year, restore on a spare machine that cannot reach the real switches.

- 2026-12-26: rehearsed in a container with one driver and one secret, wiped and restored
  into a new clone. Sign-in, the secret, and the driver came back. No equipment, no
  bookings, and the `make up` form was not tried.
