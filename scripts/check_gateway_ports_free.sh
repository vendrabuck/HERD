#!/bin/sh
# Refuse to start a stack while another stack already publishes the gateway
# ports this stack is about to bind (host ports 80 and 443 by default).
#
# Usage: check_gateway_ports_free.sh <own compose project> [<retry text>]
#        check_gateway_ports_free.sh --list <own compose project>
#
# The two host ports checked are HERD_GATEWAY_HTTP_PORT and HERD_GATEWAY_HTTPS_PORT
# (default 80 and 443; unset or empty means the default), the same variables
# docker-compose.yml publishes Traefik's HTTP and HTTPS entry points on; the
# Makefile passes the values it derives for this stack.
#
# Exits 0 when no other container publishes either host port (containers of
# the named project are ours and do not count), 1 with a message naming each
# holder otherwise, and 2 on a usage error, when the own project name is empty
# (the caller could not resolve it), when a port is not a number from 1 to
# 65535, or when Docker cannot be asked. The retry
# text (when it is not given or empty: "run 'make up'", or the `make stack-up` command
# when HERD_STACK_PORT_BASE is set) is what the message tells the user to do once
# the ports are free; the Makefile passes the command that was refused, so `make prod`
# and each gate name themselves. HERD_GATE_PROJECT, when set, names the gate project THIS
# checkout's `make gate-down` purges; a holder of exactly that name is called
# this checkout's gate stack, and any other `*-gate` holder another checkout's,
# for which the message gives the exact compose command `make gate-down` runs
# (the directory compose last started it from is shown as a hint only: a
# container recreated from another checkout carries that checkout's path).
# HERD_GATEWAY_HOST (default localhost) is the address the message says a gate
# stack serves; the Makefile passes the GATEWAY_HOST it derives from
# HERD_GATEWAY_BIND (issue #1256), so the remedy names https://<that address>,
# with `:<HTTPS port>` appended when that port is not 443. HERD_GATEWAY_URL_HINT
# (default empty) follows that URL, after a space, on each "use it as is" line: the
# Makefile passes its GATEWAY_URL_HINT, which says how to reach a loopback address
# from another machine (issue #2116), and is empty for any other address.
# A refusal ends with one line that says how to start this stack beside the holder
# instead of stopping it, the same line whoever holds the ports. It names the setting
# of every host port the stack files publish without a compose profile, not only the
# two checked here: a HERD stack on the default ports holds all of them, and any
# other holder may hold more than the two.
# HERD_STACK_PORT_BASE (default empty) is the STACK_PORT_BASE of an extra stack, which
# the Makefile passes under `make stack-up`. There make sets every port from the base,
# whatever .env says, so the last line names another base instead of the settings.
# With --list it prints one line per holder that is not ours, nothing else, and
# exits 0: "project <name> herd" for a compose project whose every container on
# those ports is its `traefik` service (com.docker.compose.service), as on every
# HERD stack, "project <name> other" for any other compose project, and
# "container <name>" for a container compose did not start (`make logs` reads it).
#
# Why: the dev stack and the gate stack a `make everything` run leaves serving
# the gateway URL publish the same host ports. Starting one while the other
# runs leaves the new Traefik unable to bind (it stays Created) and the new
# stack's services unable to resolve each other, so `make up` fails in a way
# that looks like broken code, and a gate run's tests would talk to the other
# stack's gateway. Only this stack's two gateway host ports are checked, by
# design: they are the ones every stack publishes beyond loopback and the ones
# its clients use; a stack that holds only its loopback ports (Postgres, NATS,
# the dashboard, Selenium) is not seen, and a stack on other gateway ports is
# not a holder, so two stacks on different ports run side by side. The check is
# by host port, whatever address the holder publishes it on (HERD_GATEWAY_BIND),
# so two stacks on the same ports but bound to different addresses are refused
# as well, conservatively. Only Docker containers are checked; a host process
# listening on the ports is not seen either.
set -u

list=0
if [ "${1:-}" = "--list" ]; then
    list=1
    shift
fi

if [ "$#" -lt 1 ]; then
    echo "usage: $0 [--list] <own compose project> [<retry text>]" >&2
    exit 2
fi
own=$1
retry=${2:-}
stack_base=${HERD_STACK_PORT_BASE:-}
if [ -z "$retry" ]; then
    retry="run 'make up'"
    [ -z "$stack_base" ] || retry="run 'make stack-up STACK=$own STACK_PORT_BASE=$stack_base'"
fi
if [ -z "$own" ]; then
    echo "Could not determine this checkout's compose project name (docker compose config" >&2
    echo "printed no top-level name); refusing to start rather than guess." >&2
    exit 2
fi

http_port=${HERD_GATEWAY_HTTP_PORT:-}
[ -n "$http_port" ] || http_port=80
https_port=${HERD_GATEWAY_HTTPS_PORT:-}
[ -n "$https_port" ] || https_port=443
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

# `docker ps --filter publish=<port>` matches the HOST port. Each line is the
# container's compose project (empty for a container compose did not start),
# its name, its compose service, and the directory compose was run from,
# separated by `|`. The separator is not white space on purpose: `read`
# collapses leading IFS white space, so with a tab an empty project field would
# vanish and the container name would be read as the project. The working directory comes last, so a
# `|` inside it stays in that field.
holders=""
for port in "$http_port" "$https_port"; do
    if ! out=$(docker ps --filter "publish=$port" \
            --format '{{.Label "com.docker.compose.project"}}|{{.Names}}|{{.Label "com.docker.compose.service"}}|{{.Label "com.docker.compose.project.working_dir"}}'); then
        echo "Could not ask Docker which containers publish port $port." >&2
        exit 2
    fi
    holders="$holders$out
"
done

# One line per distinct holder that is not ours: "project <name>|<working dir>"
# or "container <name>|". not_herd lists each project with a container on the
# ports that is not its `traefik` service.
blocking=""
not_herd=""
while IFS='|' read -r project name service workdir; do
    [ -n "$project$name" ] || continue
    [ "$project" = "$own" ] && continue
    if [ -n "$project" ]; then
        entry="project $project|$workdir"
        if [ "$service" != traefik ]; then
            not_herd="$not_herd$project
"
        fi
    else
        entry="container $name|"
    fi
    if ! printf '%s' "$blocking" | grep -Fqx -- "$entry"; then
        blocking="$blocking$entry
"
    fi
done <<HOLDERS
$holders
HOLDERS

if [ "$list" = 1 ]; then
    printf '%s' "$blocking" | sed 's/|.*$//' | while read -r kind holder; do
        if [ "$kind" = container ]; then
            echo "container $holder"
        elif printf '%s' "$not_herd" | grep -Fqx -- "$holder"; then
            echo "project $holder other"
        else
            echo "project $holder herd"
        fi
    done
    exit 0
fi

if [ -z "$blocking" ]; then
    exit 0
fi

own_gate=${HERD_GATE_PROJECT:-}
gateway_host=${HERD_GATEWAY_HOST:-}
[ -n "$gateway_host" ] || gateway_host=localhost
url="https://$gateway_host"
[ "$https_port" = 443 ] || url="$url:$https_port"
url_hint=${HERD_GATEWAY_URL_HINT:+ $HERD_GATEWAY_URL_HINT}
echo "Refusing to start compose project $own: another stack already publishes host port $http_port or $https_port."
while IFS='|' read -r holder workdir; do
    [ -n "$holder" ] || continue
    kind=${holder%% *}
    holder=${holder#* }
    if [ "$kind" = "container" ]; then
        echo "  Held by container $holder, which compose did not start. Stop it first."
        continue
    fi
    if [ -n "$workdir" ]; then
        echo "  Held by compose project $holder (started from $workdir)."
    else
        echo "  Held by compose project $holder."
    fi
    case "$holder" in
        *-gate)
            if [ -n "$own_gate" ] && [ "$holder" = "$own_gate" ]; then
                echo "  That is this checkout's seeded gate stack: a successful 'make everything'"
                echo "  left it serving $url, built from this checkout. Either"
                echo "    - use it as is at $url$url_hint, or"
                echo "    - run 'make gate-down' (this PURGES the gate stack's database), then $retry."
            else
                echo "  That is the seeded gate stack a successful 'make everything' in another"
                echo "  checkout left serving $url. Either"
                echo "    - use it as is at $url$url_hint, or"
                echo "    - stop it with 'docker compose -p $holder --profile e2e down -v --remove-orphans'"
                echo "      (the teardown 'make gate-down' runs in that checkout; this PURGES the gate"
                echo "      stack's database), then $retry here."
            fi
            ;;
        *)
            echo "  Stop it first, for example with: docker compose -p $holder down"
            ;;
    esac
done <<BLOCKING
$blocking
BLOCKING
# tests/unit/test_gateway_ports_guard.py compares the settings named here with the
# host ports the compose files publish.
if [ -n "$stack_base" ]; then
    echo "  Or give this stack another port base, one no other stack uses: make stack-up STACK=$own STACK_PORT_BASE=<base>. Every host port follows the base."
else
    echo "  Or give this stack host ports of its own: set each of HERD_GATEWAY_HTTP_PORT, HERD_GATEWAY_HTTPS_PORT, HERD_GATEWAY_DASHBOARD_PORT, POSTGRES_PORT, HERD_NATS_PORT, and HERD_NATS_MONITOR_PORT to a free port (see .env.example)."
fi
exit 1
