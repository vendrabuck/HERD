#!/bin/sh
# Refuse to start a stack when a file the postgres container runs at its first
# start is not readable by other users (issue #2117).
#
# Usage: check_init_files_readable.sh <file>...
#
# Exits 0 when every file named exists and has the other-read permission bit
# set, 1 with one message per file that lacks it (naming the file, its mode,
# and the chmod that fixes it), and 2 on a usage error or a file that does not
# exist. A symbolic link is judged by the file it points to. The Makefile passes
# the init files docker-compose.yml mounts under /docker-entrypoint-initdb.d/
# (POSTGRES_INIT_FILES); tests/unit/test_postgres_init_readable.py keeps the two
# lists equal.
#
# Why: compose bind-mounts infra/postgres/init.sql from the checkout, and a bind
# mount keeps the host file's owner and mode. In a checkout made under a
# restrictive umask (077) the file is mode 600, owned by the host user, and the
# container's postgres user (another uid) cannot read it: the image's first
# start fails on it, the restart skips initialization because the data
# directory exists, and the database is left with none of the service schemas.
# Testing -r would not do: the owner can always read the file. Only the
# other-read bit is checked, not whether the container's uid happens to match
# the file's owner or group, so a file at 640 is refused even where that would
# work.
set -u

if [ "$#" -lt 1 ]; then
    echo "usage: $0 <file>..." >&2
    exit 2
fi

status=0
for file in "$@"; do
    if [ ! -f "$file" ]; then
        echo "$file does not exist; it is mounted into the postgres container as an init file." >&2
        exit 2
    fi
    # `find -L <file> -prune -perm -004` prints the file only when its other-read
    # bit is set (POSIX find, the same on GNU and BSD).
    if [ -z "$(find -L "$file" -prune -perm -004)" ]; then
        mode=$(ls -lL "$file" | cut -c1-10)
        echo "Refusing to start: $file is not readable by the postgres container (mode $mode)."
        echo "  Run: chmod a+r $file   (or clone with umask 022)."
        echo "  A database volume an earlier start created while the file was unreadable has no service schemas and stays unhealthy; see 'Postgres is unhealthy: a schema init.sql creates is missing' in docs/TROUBLESHOOTING.md."
        status=1
    fi
done
exit "$status"
