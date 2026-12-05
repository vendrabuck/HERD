#!/bin/sh
# Ownership, cleanup, and image-removal checks for an isolated extra stack
# (`make stack-up`, `make stack-down`; docs/specs/DEVELOPMENT.md "A second stack").
#
# Usage: extra_stack.sh owned <compose project>
#        extra_stack.sh gone <compose project>
#        extra_stack.sh rmi <compose project>
#
# An extra stack is started with docker-compose.stack.yml layered over the test
# stack's files, which labels every container, volume, and network it creates, and
# every image it builds, `herd.extra-stack=true`. The project's objects are:
#   - containers: every container, running or stopped (`docker ps -a`), labelled
#     with the project (`com.docker.compose.project=<project>`), the set
#     `docker compose down` acts on;
#   - volumes and networks: every one labelled with the project, and every one whose
#     name starts with `<project>_`, the names compose gives the volumes and networks
#     it creates (so an unlabelled volume a `down -v` would remove by name is seen);
#   - images: every image labelled with the project, which compose puts on each
#     image it builds for that project (pulled images carry no such label).
#
# owned: exits 0 when every object of the project carries the label, or when the
#   project has no objects at all (a stack not started yet). Exits 1, printing one
#   line naming the first object without it, when any does not: the project was
#   not started by `make stack-up` (it may be the dev stack, a gate stack, a lab, or
#   another tool's, or a project whose containers are gone but whose built images
#   remain), so the stack targets must not act on it.
# gone: exits 0 when the project has no container, volume, network, or image left,
#   and 1, printing one line per leftover object, otherwise. `make stack-down` runs
#   it last to prove the teardown removed everything.
# rmi: removes every image that carries BOTH the project label and the marker
#   label, and nothing else; exits 1 when a removal fails. `make stack-down` runs it
#   after its `down`, in place of compose's `--rmi local`, which removes images by
#   name whatever built them.
#
# All three exit 2 on a usage error (a missing or malformed project name: compose
# project names are lowercase letters, digits, `-` and `_`, starting with a letter
# or digit) and when Docker cannot be asked. Messages are single lines because the
# Makefile reads `owned` through $(shell), which joins lines.
set -u

if [ "$#" -ne 2 ] || { [ "$1" != owned ] && [ "$1" != gone ] && [ "$1" != rmi ]; }; then
    echo "usage: $0 owned|gone|rmi <compose project>" >&2
    exit 2
fi
mode=$1
project=$2
case "$project" in
    "" | [!a-z0-9]* | *[!a-z0-9_-]*)
        echo "Not a compose project name: '$project' (lowercase letters, digits, '-' and '_', starting with a letter or digit)." >&2
        exit 2
        ;;
esac

LABEL=herd.extra-stack
PROJECT_LABEL="label=com.docker.compose.project=$project"

# Each image row: <id>|<repository>:<tag>. `docker image ls` cannot print a label,
# so the marked images are a second query whose filters (ANDed by Docker) add the
# marker label.
if ! marked_images=$(docker image ls --filter "$PROJECT_LABEL" --filter "label=$LABEL=true" \
        --format "{{.ID}}|{{.Repository}}:{{.Tag}}"); then
    echo "Could not ask Docker for the images of compose project $project." >&2
    exit 2
fi

if [ "$mode" = rmi ]; then
    failed=0
    while IFS='|' read -r id ref; do
        [ -n "$id" ] || continue
        # A dangling image has no name to remove it by; its ID is its own.
        case "$ref" in *"<none>"*) ref=$id ;; esac
        docker image rm "$ref" > /dev/null || failed=1
    done <<IMAGES
$marked_images
IMAGES
    exit "$failed"
fi

if ! containers=$(docker ps -a --filter "$PROJECT_LABEL" \
        --format "{{.Names}}|{{.Label \"$LABEL\"}}"); then
    echo "Could not ask Docker for the containers of compose project $project." >&2
    exit 2
fi
if ! volumes=$(docker volume ls \
        --format "{{.Name}}|{{.Label \"com.docker.compose.project\"}}|{{.Label \"$LABEL\"}}"); then
    echo "Could not ask Docker for the volumes of compose project $project." >&2
    exit 2
fi
if ! networks=$(docker network ls \
        --format "{{.Name}}|{{.Label \"com.docker.compose.project\"}}|{{.Label \"$LABEL\"}}"); then
    echo "Could not ask Docker for the networks of compose project $project." >&2
    exit 2
fi
if ! images=$(docker image ls --filter "$PROJECT_LABEL" --format "{{.ID}}|{{.Repository}}:{{.Tag}}"); then
    echo "Could not ask Docker for the images of compose project $project." >&2
    exit 2
fi

objects=""
while IFS='|' read -r name value; do
    [ -n "$name" ] || continue
    objects="${objects}container|$name|$value
"
done <<CONTAINERS
$containers
CONTAINERS
for kind in volume network; do
    if [ "$kind" = volume ]; then rows=$volumes; else rows=$networks; fi
    while IFS='|' read -r name owner value; do
        [ -n "$name" ] || continue
        case "$name" in
            "${project}"_*) ;;
            *) [ "$owner" = "$project" ] || continue ;;
        esac
        objects="${objects}$kind|$name|$value
"
    done <<ROWS
$rows
ROWS
done
while IFS='|' read -r id ref; do
    [ -n "$id" ] || continue
    value=""
    case "
$marked_images
" in
        *"
$id|"*) value=true ;;
    esac
    case "$ref" in *"<none>"*) ref=$id ;; esac
    objects="${objects}image|$ref|$value
"
done <<IMAGES
$images
IMAGES

if [ "$mode" = gone ]; then
    [ -n "$objects" ] || exit 0
    printf '%s' "$objects" | while IFS='|' read -r kind name value; do
        echo "Left behind by compose project $project: $kind $name"
    done
    exit 1
fi

while IFS='|' read -r kind name value; do
    [ -n "$kind" ] || continue
    if [ "$value" != true ]; then
        echo "Refusing to act on compose project $project: its $kind $name has no $LABEL=true label, so 'make stack-up' did not start it (it may be the dev stack, a gate stack, or another project); pick another STACK name."
        exit 1
    fi
done <<OBJECTS
$objects
OBJECTS
exit 0
