#!/bin/sh
# Start the stack for the CI `integration` job and the nightly (issue #2039):
# `docker compose up -d`, with the host's listeners on the gateway ports printed
# first, and printed again when Docker cannot bind one of them.
#
# Usage: ci_stack_up.sh   (both workflows run it through `make _ci-stack-up`)
#
# Environment:
#   HERD_GATEWAY_HTTP_PORT, HERD_GATEWAY_HTTPS_PORT  the gateway's host ports
#       (default 80 and 443; unset or empty means the default); the Makefile
#       passes the values it derives, the ones docker-compose.yml publishes.
#   HERD_CI_STACK_UP_ATTEMPTS  how many times `docker compose up -d` may run in
#       all (default 3, a whole number from 1).
#   HERD_CI_STACK_UP_DELAY  seconds to wait before running it again (default 10,
#       a whole number from 0).
#   CI  when "true" (GitHub Actions sets it), the listeners are listed through
#       `sudo -n ss`, so the line names the process of any user; otherwise
#       through plain `ss`, which names only the caller's own processes.
#
# Why: on GitHub's hosted runners some VMs run a process of the runner's own,
# `outbound-proxy`, that listens on 127.0.0.2:443 for the whole job, and Docker
# cannot bind 0.0.0.0:443 beside it ("failed to bind host port 0.0.0.0:443/tcp:
# address already in use"). Both workflows therefore publish the gateway on
# host ports 10080 and 10443 (their job env); this script is what makes the
# next port the runner takes name itself in the log.
#
# Behavior: it lists the listeners on both gateway ports (or "(none)") and runs
# `docker compose up -d`, its output passed through. Exit 0 when that succeeds.
# When it fails and its output says Docker could not bind one of the two
# gateway host ports because the address is already in use, the script lists
# the listeners on that port again and, while attempts remain, waits the delay
# and runs `docker compose up -d` again (compose starts what is not running
# yet). After the last attempt it exits with compose's status. Any other
# failure is not retried: it exits at once with compose's status, so a stack
# that cannot start for a reason of its own fails as before. Exit 2 on a
# setting that is not a number in range.
set -u

http_port=${HERD_GATEWAY_HTTP_PORT:-}
[ -n "$http_port" ] || http_port=80
https_port=${HERD_GATEWAY_HTTPS_PORT:-}
[ -n "$https_port" ] || https_port=443
attempts=${HERD_CI_STACK_UP_ATTEMPTS:-}
[ -n "$attempts" ] || attempts=3
delay=${HERD_CI_STACK_UP_DELAY:-}
[ -n "$delay" ] || delay=10

for port in "$http_port" "$https_port"; do
    case "$port" in
        "" | *[!0-9]* | 0* | ??????*)
            echo "Not a host port number: '$port' (HERD_GATEWAY_HTTP_PORT, HERD_GATEWAY_HTTPS_PORT)." >&2
            exit 2
            ;;
    esac
    if [ "$port" -gt 65535 ]; then
        echo "Not a host port number: '$port' (HERD_GATEWAY_HTTP_PORT, HERD_GATEWAY_HTTPS_PORT)." >&2
        exit 2
    fi
done
case "$attempts" in
    "" | *[!0-9]* | 0*)
        echo "HERD_CI_STACK_UP_ATTEMPTS must be a whole number from 1, not '$attempts'." >&2
        exit 2
        ;;
esac
case "$delay" in
    "" | *[!0-9]*)
        echo "HERD_CI_STACK_UP_DELAY must be a whole number of seconds, not '$delay'." >&2
        exit 2
        ;;
esac

# Prints every TCP listener on the given ports, one `ss` line each, or "(none)".
list_listeners() {
    filter="( sport = :$1"
    shift
    for p in "$@"; do
        filter="$filter or sport = :$p"
    done
    filter="$filter )"
    if [ "${CI:-}" = "true" ]; then
        found=$(sudo -n ss -Hltnp "$filter" 2>&1) || found="(ss could not list them: $found)"
    else
        found=$(ss -Hltnp "$filter" 2>&1) || found="(ss could not list them: $found)"
    fi
    if [ -n "$found" ]; then
        printf '%s\n' "$found"
    else
        echo "(none)"
    fi
}

work=$(mktemp -d) || exit 1
trap 'rm -rf "$work"' EXIT

echo "Listeners on gateway host ports $http_port and $https_port before the stack starts:"
list_listeners "$http_port" "$https_port"

attempt=1
while :; do
    # The status is written from inside the group, so the pipe through tee keeps
    # compose's output streaming into the log and still returns compose's status.
    { docker compose up -d 2>&1; echo "$?" > "$work/rc"; } | tee "$work/out"
    rc=$(cat "$work/rc")
    [ "$rc" = 0 ] && exit 0

    held=
    for port in "$http_port" "$https_port"; do
        if grep -Eq "failed to bind host port [^ ]*:$port/tcp: address already in use" "$work/out"; then
            held=$port
            break
        fi
    done
    if [ -z "$held" ]; then
        echo "docker compose up -d failed (exit $rc), not on a held gateway port: not retried." >&2
        exit "$rc"
    fi

    echo "Docker could not bind gateway host port $held: something this job did not start holds it. Listeners on it now:" >&2
    list_listeners "$held" >&2
    if [ "$attempt" -ge "$attempts" ]; then
        echo "Gave up after $attempts attempt(s): gateway host port $held stayed in use." >&2
        exit "$rc"
    fi
    attempt=$((attempt + 1))
    echo "Running docker compose up -d again in ${delay}s (attempt $attempt of $attempts)." >&2
    sleep "$delay"
done
