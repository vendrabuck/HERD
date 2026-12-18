#!/bin/sh
# Refuse to start a stack when a file the postgres container runs at its first
# start is not readable by other users (issue #2117).
#
# Usage: check_init_files_readable.sh <file>...
#
# Exits 0 when every file named exists and has the other-read permission bit
# set; 1 with one line per file that lacks it (naming the file and its mode),
# followed once by the remedy; and 2 on a usage error or a file that does not
# exist. A symbolic link is judged by the file it points to. The Makefile passes
# the init files docker-compose.yml mounts under /docker-entrypoint-initdb.d/
# (POSTGRES_INIT_FILES); tests/unit/test_postgres_init_readable.py keeps the two
# lists equal.
#
# Why: compose bind-mounts infra/postgres/init.sql from the checkout, and a bind
# mount keeps the host file's owner and mode. In a checkout made under a umask
# that takes read access away from other users (077 gives mode 600, 027 gives
# 640), the file is owned by the host user, and the container's postgres user
# (another uid, so "other" to the file) cannot read it: the image's first
# start fails on it, the restart skips initialization because the data
# directory exists, and the database is left with none of the service schemas.
# Testing -r would not do: the owner can always read the file. Only the
# other-read bit is checked, not whether the container's uid happens to match
# the file's owner or group, so a file at 640 is refused even where that would
# work.
#
# The remedy covers the whole checkout, not the one file: under such a umask no
# tracked file or directory is readable by other users, the service Dockerfiles COPY the
# source and switch to a non-root user without setting modes, so each image's
# own code is unreadable too (PermissionError at start). Making the tracked
# files readable and the directories of the checked-out commit readable and
# searchable, then rebuilding, fixes both. The printed command changes nothing
# untracked (.env, the TLS key, a folder of the operator's own), nor the top
# directory or .git; its two halves are joined by `;`, not `&&`, so a tracked
# file missing from the working tree (chmod reports it) does not stop the
# directories being opened. Only this one file is checked here: a checkout
# whose init.sql someone made readable by hand passes and its images still
# fail (issue #2117's follow-up).
set -u

if [ "$#" -lt 1 ]; then
    echo "usage: $0 <file>..." >&2
    exit 2
fi

refused=0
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
        refused=1
    fi
done
if [ "$refused" -eq 1 ]; then
    echo "  The checkout was made under a umask that takes read access away from other users (077 or 027, for example), so the service images built from it cannot read their own code either: fix the whole checkout, not this file."
    echo "  Clone again under umask 022, or run this in the checkout's top directory, then run make up again, which rebuilds the images:"
    echo "    git ls-files -z | xargs -0 chmod a+rX; git ls-tree -r -d -z --name-only HEAD | xargs -0 chmod a+rx"
    echo "  It makes every tracked file readable and every directory of the checked-out commit below the top one readable and searchable; it changes nothing untracked, so .env and the TLS key keep their modes. A checkout made under such a umask is not expected to work beyond that."
    echo "  A database volume an earlier start created while the file was unreadable has no service schemas and stays unhealthy; see 'Postgres is unhealthy: a schema init.sql creates is missing' in docs/TROUBLESHOOTING.md."
fi
exit "$refused"
