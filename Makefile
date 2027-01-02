# Service lists (single source of truth)
#
# SERVICES:    every backend service with a pytest suite.
# DB_SERVICES: subset that owns a Postgres schema and ships Alembic migrations.
#              These are also the services worth opening a shell into.
SERVICES := common auth inventory reservations cabling acl execution config ai-orchestrator user-profile notifications integration secrets
DB_SERVICES := auth inventory reservations cabling acl execution user-profile notifications ai-orchestrator integration secrets

# Repo-root Python that lives outside services/, so it is not covered by the
# workspace ruff config's default discovery and lint/format must target it
# explicitly. Add new repo-root packages or scripts here so they are linted and
# format-checked locally and in CI. Today this is the seedtools seeding package
# (issue #791), the CI image-vs-lock guard script (issue #593), the manual search
# index generator (issue #1298), the CI change-scope classifier, the gate summary
# script (issue #1664), the `make init` script (issue #1310), the gate's purpose
# drain (issue #2076), the recursion census (issue #2036), all of tests/ (the e2e,
# integration, contract, load, NOS lab, AI eval, and repo-root unit suites; issue
# #1557), the driver
# packages under drivers/ (issue #1557), and the restarter with its tests
# (infra/restarter/, issue #1326), and the AI mock with its tests (infra/ai-mock/,
# issue #1408). The same list is spelled out in CI's two ruff steps
# (.github/workflows/ci.yml); keep them identical.
ROOT_PY := seedtools/ scripts/check_image_matches_lock.py scripts/build_manual_search_index.py scripts/manual_shots.py scripts/change_scope.py scripts/changelog_fragments.py scripts/check_bug_priority_labels.py scripts/gate_summary.py scripts/init_env.py scripts/purpose_drain.py scripts/recursion_census.py scripts/run_bounded.py tests/ drivers/ infra/restarter/ infra/ai-mock/

# The ephemeral master/everything gate stack runs in its OWN compose project so
# its volumes never collide with the dev stack's: the gate is always born fresh
# (gate-clean purges only the gate project) and `make up` after a gate run
# restores the dev stack WITH its data, no reseed needed. A SUCCESSFUL
# `make everything` leaves its gate stack running and seeded (both projects
# publish the same host ports, so run `make gate-down` before `make up`, which
# refuses to start while another project holds them);
# master always tears its gate stack down. Lowercased because
# compose project names reject uppercase (leading non-alphanumerics are
# stripped, also a compose rule); derived from the directory so worktree gates
# are isolated per-worktree too.
#
# Gate-phase sub-makes that run tests pass COMPOSE_PROJECT_NAME=$(GATE_PROJECT)
# on the command line: make exports command-line variables to recipe
# environments, so every bare `docker compose` in those recipes AND in test
# code (integration tests stop/start containers, the config e2e test execs
# into the config container) resolves to the gate project. A standalone
# `make test-e2e` or `make test-integration` has no override and targets the
# dev stack as before.
GATE_PROJECT := $(shell printf '%s' '$(notdir $(CURDIR))' | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-\n' '-' | sed 's/^[^a-z0-9]*//')-gate
GATE_COMPOSE := docker compose -p $(GATE_PROJECT)

# The compose files of a stack that decides a result (issue #1408): the two every
# stack reads, plus docker-compose.ai-mock.yml, which points the ai-orchestrator at the
# scripted AI mock (infra/ai-mock) and fixes the AI settings a test's outcome depends
# on, whatever `.env` says. master's and everything's stack phase export it as
# COMPOSE_FILE, so every `docker compose` call in that phase (the gate's own, the
# sub-makes', and the test code's) reads all three; ci.yml's integration job and
# nightly.yml's full-stack job set the same value in their env block. `make up`,
# `make prod`, and a standalone `make test-integration` never set it. Pinned by
# tests/unit/test_ai_mock_wiring.py.
TEST_STACK_COMPOSE_FILE := docker-compose.yml:docker-compose.override.yml:docker-compose.ai-mock.yml

# The dev stack's own compose project name, same derivation as GATE_PROJECT
# minus the "-gate" suffix. This equals docker compose's own default only when
# the directory name has no `_`, `.`, or space (compose keeps `_` and drops `.`
# and spaces; this maps all three to `-`) and `.env` sets no
# COMPOSE_PROJECT_NAME (make never reads `.env`); the gateway ports guard asks
# compose instead (COMPOSE_OWN_PROJECT_CMD). Used by nos-attach/nos-detach below to find the dev stack's
# network from a worktree whose CURDIR-derived name would otherwise be wrong;
# an explicit COMPOSE_PROJECT_NAME always wins, the same override
# _gate-ldap-stack-tests supports.
DEV_PROJECT := $(shell printf '%s' '$(notdir $(CURDIR))' | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-\n' '-' | sed 's/^[^a-z0-9]*//')

# Build identifier (issue #846), computed on the HOST because .git is in no
# Docker build context. HERD_BUILD is `git describe --tags --always --dirty`:
# the tag alone at a tagged commit, otherwise `vX.Y.Z-N-g<hash>` counting
# commits since the last tag, or a bare short hash when there are no tags
# reachable (a shallow CI checkout). HERD_BUILD_DATE is the HEAD COMMIT date
# in UTC ISO 8601, not the wall clock: a wall-clock value would change on
# every `make up` and recreate all 14 containers HERD builds, while the commit date is
# stable for a given commit and reproducible. Both degrade to `dev` (empty
# for the date) when git is missing or CURDIR is not a repository. The
# ifeq/origin guard, not a plain `?=`, keeps the git calls out of every make
# invocation once a value is already exported (CI or a release script sets
# one): origin reports "undefined" only when nothing, including the
# environment, has given the variable a value yet.
ifeq ($(origin HERD_BUILD), undefined)
HERD_BUILD := $(shell git describe --tags --always --dirty 2>/dev/null)
ifeq ($(strip $(HERD_BUILD)),)
HERD_BUILD := dev
endif
endif
export HERD_BUILD

ifeq ($(origin HERD_BUILD_DATE), undefined)
HERD_BUILD_DATE := $(shell TZ=UTC git log -1 --date=format-local:%Y-%m-%dT%H:%M:%SZ --format=%cd 2>/dev/null)
endif
export HERD_BUILD_DATE

# Values make reads the way docker compose interpolates them (issue #1256): an
# environment or command-line value wins, otherwise the last line of the repo-root
# `.env` that sets NAME, in every shape compose's own `.env` reader accepts: leading
# white space, an `export ` prefix, `NAME=value` or `NAME: value` with white space
# around the `=` or `:`, quotes, and a trailing ` #` comment (no `.env` means
# unset). Make never reads `.env` itself. $(call env_or_dotenv,NAME) is the value,
# empty when neither sets it. A port is a decimal number to compose, leading zeros
# dropped (`0443` publishes 443, `08443` publishes 8443), so $(call env_port,NAME)
# drops them too: the URL make derives names the port compose publishes.
dotenv_value = $(shell [ -f .env ] && sed -n -E 's/^[[:space:]]*(export[[:space:]]+)?$(1)[[:space:]]*[=:][[:space:]]*//p' .env | tail -n 1 | sed -E 's/[[:space:]]+\#.*$$//' | tr -d "\"' \t\r")
env_or_dotenv = $(if $(filter undefined,$(origin $(1))),$(call dotenv_value,$(1)),$(strip $($(1))))
strip_zeros = $(if $(and $(filter 0%,$(1)),$(filter-out 0,$(1))),$(call strip_zeros,$(patsubst 0%,%,$(1))),$(1))
env_port = $(call strip_zeros,$(call env_or_dotenv,$(1)))

# An isolated extra stack (docs/specs/DEVELOPMENT.md "A second stack"). STACK names
# its compose project and STACK_PORT_BASE (10000, 20000, 30000, 40000, or 50000)
# moves every host port the stack publishes up by that much: the gateway's HTTPS
# port to STACK_PORT_BASE+443, the dashboard +8080, Postgres +5433, NATS +4222 and
# +8222, Selenium +4444 and +7900. Every default port is under 10000, so stacks on
# different bases never share a port, nor share one with a stack on the defaults.
# (An extra stack publishes no plain-HTTP port, docker-compose.stack.yml drops it;
# base+80 stays reserved for it, and the gateway ports guard still checks it.)
#
# Given STACK, only the targets in STACK_TARGETS run; make stops on any other goal
# at parse time, before any recipe and before Docker is asked anything, and so on
# `make` with no goal (help) and on any goal list naming one. A target is listed
# only when every docker and compose call its recipe, its prerequisites, its
# sub-makes, and the test code it runs make acts on the stack's own project: a bare
# `docker compose`, which takes the exported COMPOSE_PROJECT_NAME (STACK) and
# COMPOSE_FILE (the test stack's files plus docker-compose.stack.yml, the
# extra-stack marker), or STACK_COMPOSE, which names both. A target with a project
# of its own (`-p $(GATE_PROJECT)`, a lab's project), its own `-f` list (`make
# prod`), or a call no project scopes (`docker image prune`, `docker run`) is not
# listed, and a target added to this file later is refused until someone adds it.
# tests/unit/test_extra_stack.py runs every target of this file under STACK with a
# stub docker and fails on a state-changing call outside the stack's project, on
# a compose call that only reads (`logs`, `ps`) unless it names or inherits the
# stack's project, and on a compose call whose global options it cannot read.
# The port variables below are set from the base and exported, as are
# COMPOSE_PROJECT_NAME and COMPOSE_FILE; a value from the environment, the command
# line, or an --eval cannot redirect them, nor widen STACK_TARGETS or skip the
# ownership check (every variable of this block is `override`, and an --eval runs
# before this file, whose later `override` wins; STACK refuses --eval as well). Then
# scripts/extra_stack.sh refuses a STACK whose containers, volumes, networks, or
# built images lack the marker label: a project `make stack-up` did not start (the
# dev stack, a gate stack, a lab) is never acted on. `make stack-up` and
# `make stack-down` start and remove one.
override STACK_COMPOSE_FILE := $(TEST_STACK_COMPOSE_FILE):docker-compose.stack.yml
override STACK_PORT_BASES := 10000 20000 30000 40000 50000
override STACK_NAME_CHARS := a b c d e f g h i j k l m n o p q r s t u v w x y z 0 1 2 3 4 5 6 7 8 9 - _
override STACK_TARGETS := stack-up stack-down gateway-url down logs \
	test-contract test-integration test-smoke test-e2e test-e2e-seeded _test-e2e-run test-e2e-stop test-load test-load-slow-drivers test-load-device-plans test-load-assistant-turns test-load-import-rehearsals \
	seed seed-frr seed-nos seed-manual manual-screenshots manual-screenshots-check \
	migrate $(addprefix migrate-,$(DB_SERVICES))
override strip_chars = $(if $(2),$(call strip_chars,$(subst $(firstword $(2)),,$(1)),$(wordlist 2,$(words $(2)),$(2))),$(1))
# The goal checks below read MAKECMDGOALS, which make sets to the goals given (origin
# `default`) or leaves unset when there are none (origin `undefined`). A value from
# the command line, the environment, MAKEFLAGS, or --eval would hide the real goals
# from every check, so make stops on one, with or without STACK.
ifeq ($(filter default undefined,$(origin MAKECMDGOALS)),)
$(error MAKECMDGOALS is make's own list of the goals given, not a setting (here its origin is $(origin MAKECMDGOALS)); remove it from the command line, the environment, and --eval)
endif
ifneq ($(filter stack-up stack-down,$(MAKECMDGOALS)),)
ifeq ($(strip $(STACK)),)
$(error stack-up and stack-down need STACK=<compose project> and STACK_PORT_BASE=<one of $(STACK_PORT_BASES)>)
endif
endif
# STACK or STACK_PORT_BASE given in any form (on the command line, in the environment,
# through MAKEFLAGS or --eval, even empty or blank) asks for the extra-stack mode, so
# a blank STACK stops make rather than falling back to the default stack: `make
# STACK=$S down` or `STACK=$S make down` with S unset would otherwise act on the
# default project. Make cannot tell `export STACK=` in a shell profile from the
# second form, so that stops plain `make up` too; unset STACK there.
ifeq ($(strip $(STACK)),)
ifneq ($(filter-out undefined,$(origin STACK) $(origin STACK_PORT_BASE)),)
$(error STACK is empty or blank but STACK or STACK_PORT_BASE is given (on the command line, in the environment, in MAKEFLAGS, or by --eval): name the extra stack with STACK=<compose project> and STACK_PORT_BASE=<one of $(STACK_PORT_BASES)>, or unset both for the default stack)
endif
endif
ifneq ($(strip $(STACK)),)
# --eval runs makefile text before this file is read; it could add a prerequisite to
# an allowed target, so STACK refuses it.
ifneq ($(filter --eval=%,$(MAKEFLAGS)),)
$(error STACK=$(STACK) does not work with --eval)
endif
ifneq ($(words $(STACK))$(call strip_chars,$(STACK),$(STACK_NAME_CHARS))$(filter -% _%,$(STACK)),1)
$(error STACK must be a compose project name: lowercase letters, digits, - and _, starting with a letter or digit)
endif
ifneq ($(words $(STACK_PORT_BASE))$(filter $(STACK_PORT_BASES),$(STACK_PORT_BASE)),1$(STACK_PORT_BASE))
$(error STACK_PORT_BASE must be one of $(STACK_PORT_BASES) when STACK is set)
endif
override STACK_REFUSED := $(filter-out $(STACK_TARGETS),$(or $(MAKECMDGOALS),help))
ifneq ($(STACK_REFUSED),)
$(error STACK=$(STACK) does not work with $(STACK_REFUSED) (it would act on a project other than the stack, or is not needed for one); the targets that work with STACK: $(STACK_TARGETS))
endif
# The manual targets' option variables reach their tools' command lines, where an
# option could name another stack (scripts/manual_shots.py's --base-url, in any
# abbreviation, beats E2E_HOST_BASE_URL), so under STACK each word of the unexpanded
# text of MANUAL_SHOTS_ARGS and SEED_MANUAL_ARGS ($(value ...), not what it expands
# to here) must be --only, --only=<value>, or a value: letters, digits, and - _ / .
# only, not starting with -. A quote, a $, or any other character the shell would
# rewrite is refused with them; refusing every $ refuses every make reference too,
# such as $(if $@,...), which is empty here and an option in the recipe. The judged
# text is then pinned with override :=, so the recipe expands exactly that text
# whether the variable came from the command line, the environment, or MAKEFLAGS.
# Makefile text added with a second -f or MAKEFILES can rewrite any recipe; this
# check does not look at it.
override STACK_ARG_CHARS := $(STACK_NAME_CHARS) A B C D E F G H I J K L M N O P Q R S T U V W X Y Z / .
override stack_arg_ok = $(or $(filter --only,$(1)),$(if $(call strip_chars,$(patsubst --only=%,%,$(1)),$(STACK_ARG_CHARS)),,$(if $(filter -%,$(patsubst --only=%,only=%,$(1))),,ok)))
override STACK_ARGS_REFUSED := $(strip $(foreach w,$(value MANUAL_SHOTS_ARGS) $(value SEED_MANUAL_ARGS),$(if $(call stack_arg_ok,$(w)),,$(w))))
ifneq ($(STACK_ARGS_REFUSED),)
$(error STACK=$(STACK) takes only --only <value> in MANUAL_SHOTS_ARGS and SEED_MANUAL_ARGS, not $(STACK_ARGS_REFUSED): another option, such as --base-url, could aim a tool at a stack other than $(STACK))
endif
override MANUAL_SHOTS_ARGS := $(value MANUAL_SHOTS_ARGS)
override SEED_MANUAL_ARGS := $(value SEED_MANUAL_ARGS)
override STACK_PORTS := $(foreach p,80 443 8080 5433 4222 8222 4444 7900,$(shell echo $$(($(STACK_PORT_BASE) + $(p)))))
override HERD_GATEWAY_HTTP_PORT := $(word 1,$(STACK_PORTS))
override HERD_GATEWAY_HTTPS_PORT := $(word 2,$(STACK_PORTS))
override HERD_GATEWAY_DASHBOARD_PORT := $(word 3,$(STACK_PORTS))
override POSTGRES_PORT := $(word 4,$(STACK_PORTS))
override HERD_NATS_PORT := $(word 5,$(STACK_PORTS))
override HERD_NATS_MONITOR_PORT := $(word 6,$(STACK_PORTS))
override HERD_SELENIUM_PORT := $(word 7,$(STACK_PORTS))
override HERD_SELENIUM_VNC_PORT := $(word 8,$(STACK_PORTS))
override COMPOSE_PROJECT_NAME := $(STACK)
override COMPOSE_FILE := $(STACK_COMPOSE_FILE)
export HERD_GATEWAY_HTTP_PORT HERD_GATEWAY_HTTPS_PORT HERD_GATEWAY_DASHBOARD_PORT POSTGRES_PORT \
	HERD_NATS_PORT HERD_NATS_MONITOR_PORT HERD_SELENIUM_PORT HERD_SELENIUM_VNC_PORT \
	COMPOSE_PROJECT_NAME COMPOSE_FILE
override STACK_OWNER_CHECK := $(shell sh scripts/extra_stack.sh owned '$(STACK)' 2>&1)
ifneq ($(.SHELLSTATUS),0)
$(error $(or $(STACK_OWNER_CHECK),scripts/extra_stack.sh could not check compose project $(STACK)))
endif
endif
# Every compose call the stack targets make names the project and the files
# explicitly, whatever the environment holds.
override STACK_COMPOSE := docker compose -p $(STACK) $(foreach f,$(subst :, ,$(STACK_COMPOSE_FILE)),-f $(f))

# Gateway address (issue #1256). docker compose publishes Traefik's HTTP and HTTPS
# entry points on ${HERD_GATEWAY_BIND:-0.0.0.0}, host ports
# ${HERD_GATEWAY_HTTP_PORT:-80} and ${HERD_GATEWAY_HTTPS_PORT:-443}, each value from
# the shell environment first and the repo-root `.env` second, as compose
# interpolation does; make reads them the same way (env_or_dotenv above), an empty
# value meaning the default. GATEWAY_HOST is the address the host-side harnesses
# reach the stack at: `localhost` when the bind is empty or 0.0.0.0 (every
# interface, the default), otherwise the value as written. GATEWAY_URL is
# https://<GATEWAY_HOST>, with `:<HTTPS port>` appended when that port is not 443.
# HERD_BASE_URL (seedtools, the integration, contract, and NOS lab via-stack
# suites, and test-load) and E2E_HOST_BASE_URL (Playwright and the Selenium
# fixtures' host-side API calls) are exported with that URL as their default, so
# every stack-addressing sub-process follows the bind address and the port; a
# value already in the environment still wins (`?=`), except under STACK, where
# the stack's own URL always wins. `make gateway-url` prints the derived URL.
# The host-side clients of the loopback ports follow their variables the same way:
# NATS_URL_HOST (the integration suite's broker connection) from HERD_NATS_PORT,
# SELENIUM_HUB (the e2e suite's WebDriver endpoint) from HERD_SELENIUM_PORT, and
# POSTGRES_HOST_PORT (the Postgres-live gate phase's DSN) from POSTGRES_PORT.
GATEWAY_BIND := $(call env_or_dotenv,HERD_GATEWAY_BIND)
GATEWAY_HOST := $(if $(filter-out 0.0.0.0,$(GATEWAY_BIND)),$(GATEWAY_BIND),localhost)
GATEWAY_HTTP_PORT := $(or $(call env_port,HERD_GATEWAY_HTTP_PORT),80)
GATEWAY_HTTPS_PORT := $(or $(call env_port,HERD_GATEWAY_HTTPS_PORT),443)
GATEWAY_URL := https://$(GATEWAY_HOST)$(if $(filter-out 443,$(GATEWAY_HTTPS_PORT)),:$(GATEWAY_HTTPS_PORT))
# GATEWAY_URL_TO_OPEN is the address as a message tells a person to open it (issue
# #2116): GATEWAY_URL, followed by GATEWAY_URL_HINT when GATEWAY_HOST is a loopback
# name (localhost, 127.*, ::1), since a reader on another machine who opens that URL
# reaches their own machine. With the bind empty or 0.0.0.0 the stack also answers on
# every address of this host, so the hint says to open one of those; with the bind set
# to a loopback address it answers nowhere else, so the hint says to change the bind.
# Both name HERD_GATEWAY_BIND and .env.example, which documents it (the Makefile
# names no tracked markdown document: tests/unit/test_change_scope_wiring.py). Every line that tells a
# person where to open HERD (the closing lines of dev and seed, the stack-up and
# everything banners, the gate guard's "use it as is" remedy) prints this, never
# GATEWAY_URL; GATEWAY_URL itself, and so every harness URL and `make gateway-url`,
# is unchanged. No address of the host is guessed. Pinned in
# tests/unit/test_gateway_ports_guard.py.
GATEWAY_URL_HINT_ALL := (this address works on this machine only; from another machine open https://<this machine's address>$(if $(filter-out 443,$(GATEWAY_HTTPS_PORT)),:$(GATEWAY_HTTPS_PORT)), and HERD_GATEWAY_BIND in .env picks the addresses HERD answers on, as .env.example explains)
GATEWAY_URL_HINT_LOOPBACK := (this address works on this machine only, and HERD_GATEWAY_BIND in .env limits HERD to it; to reach HERD from another machine set HERD_GATEWAY_BIND to one of this machine's addresses, as .env.example explains)
GATEWAY_URL_HINT := $(if $(filter localhost 127.% ::1,$(GATEWAY_HOST)),$(if $(filter-out 0.0.0.0,$(GATEWAY_BIND)),$(GATEWAY_URL_HINT_LOOPBACK),$(GATEWAY_URL_HINT_ALL)))
GATEWAY_URL_TO_OPEN := $(GATEWAY_URL)$(if $(GATEWAY_URL_HINT), $(GATEWAY_URL_HINT))
POSTGRES_HOST_PORT := $(or $(call env_port,POSTGRES_PORT),5433)
NATS_HOST_PORT := $(or $(call env_port,HERD_NATS_PORT),4222)
SELENIUM_HOST_PORT := $(or $(call env_port,HERD_SELENIUM_PORT),4444)
HERD_BASE_URL ?= $(GATEWAY_URL)/api
E2E_HOST_BASE_URL ?= $(GATEWAY_URL)
NATS_URL_HOST ?= nats://localhost:$(NATS_HOST_PORT)
SELENIUM_HUB ?= http://localhost:$(SELENIUM_HOST_PORT)/wd/hub
ifneq ($(strip $(STACK)),)
# The stack's own addresses win over any inherited value. SEED_BASE_URL is set
# too because seedtools reads it before HERD_BASE_URL, so an exported one would
# seed whatever stack it names; E2E_BASE_URL (the Selenium browser's address for
# the gateway, inside the stack's network) is the stack's own Traefik, its
# default. CORS_ORIGINS is the stack's own origin (its pages call the API on that
# origin), and its e2e failure artifacts and load stats go to directories of its
# own (unless set), so two stacks' runs never overwrite each other's.
override HERD_BASE_URL := $(GATEWAY_URL)/api
override SEED_BASE_URL := $(GATEWAY_URL)/api
override E2E_HOST_BASE_URL := $(GATEWAY_URL)
override E2E_BASE_URL := https://traefik
override NATS_URL_HOST := nats://localhost:$(NATS_HOST_PORT)
override SELENIUM_HUB := http://localhost:$(SELENIUM_HOST_PORT)/wd/hub
override CORS_ORIGINS := $(GATEWAY_URL)
HERD_E2E_ARTIFACT_DIR ?= $(or $(TMPDIR),/tmp)/herd-e2e-artifacts-$(STACK)
HERD_LOAD_RESULTS_DIR ?= $(or $(TMPDIR),/tmp)/herd-load-results-$(STACK)
export SEED_BASE_URL E2E_BASE_URL CORS_ORIGINS HERD_E2E_ARTIFACT_DIR HERD_LOAD_RESULTS_DIR
endif
export HERD_BASE_URL E2E_HOST_BASE_URL NATS_URL_HOST SELENIUM_HUB

# Coverage package name per service. Most are app/; common ships herd_common/.
cov_pkg = $(if $(filter common,$(1)),herd_common,app)

# Self-documenting help is the default goal: a bare `make` prints the target list.
.DEFAULT_GOAL := help

.PHONY: help version gateway-url change-scope changelog changelog-release function-budget init certs audit master master-quick master-clean everything everything-noload everything-withsummary \
	up dev prod down build logs restart stack-up stack-down \
	migrate test coverage \
	$(addprefix test-,$(SERVICES)) \
	$(addprefix coverage-,$(SERVICES)) \
	$(addprefix migrate-,$(DB_SERVICES)) \
	$(addprefix shell-,$(DB_SERVICES)) \
	test-frontend test-frontend-tz check-image-lock test-integration test-integration-ai test-integration-service test-contract test-load test-load-ui test-load-slow-drivers test-load-device-plans test-load-assistant-turns test-load-import-rehearsals test-e2e test-e2e-seeded test-e2e-stop test-smoke test-auth-ldap test-auth-oidc ai-eval \
	test-root test-restarter test-ai-mock recursion-census coverage-restarter coverage-ai-mock coverage-parallel coverage-frontend _gate-backend-coverage \
	coverage-shard-guards coverage-shard-execution coverage-shard-rest \
	install frontend-install frontend-dev manual-index manual-screenshots manual-screenshots-check lint format clean clean-data gate-clean gate-down seed seed-frr seed-nos seed-manual \
	ldap-up ldap-down ldap-status ldap-logs ldap-reset _gate-ldap-tests \
	oidc-up oidc-down oidc-status _gate-oidc-tests \
	nos-up nos-down nos-status nos-logs nos-reset nos-attach nos-detach \
	nos-test-dialect nos-test-feature \
	_gate-ldap-stack-tests _gate-oidc-stack-tests _gate-pg-live-tests \
	_master-stack-up _master-wait-healthy _master-stack-down _gate-ai-mock-off _gate-purpose-drain _gate-purpose-check _gate-purpose-report gate-purpose-drain _everything-seed _clean-images _test-e2e-run \
	_assert-gateway-ports-free _assert-gate-ports-free _assert-init-files-readable _assert-test-deps _ci-stack-up \
	_collect-stack-diagnostics _collect-nos-lab-diagnostics

## --- Meta ---

# -- Help ---------------------------------------------------------------------
#
# `make` or `make help` prints every target annotated with a `## ` comment on the
# same line, grouped under the `## --- heading ---` markers below. Add a `## text`
# suffix to a target's rule line to surface it here; per-service generated targets
# (test-<svc>, migrate-<svc>, ...) are summarized rather than listed individually.

help:  ## Show this help (the default target)
	@echo "HERD Makefile. Common targets:"
	@echo ""
	@awk 'BEGIN {FS = ":.*## "} \
		/^## --- / {sub(/^## --- /, ""); sub(/ ---$$/, ""); printf "\n%s\n", $$0; next} \
		/^[a-zA-Z0-9_-]+:.*## / {printf "  %-22s %s\n", $$1, $$2}' $(MAKEFILE_LIST)
	@echo ""
	@echo "Per-service targets (one per name in SERVICES / DB_SERVICES):"
	@echo "  test-<svc>      run one service's unit suite (integration: test-integration-service)"
	@echo "  coverage-<svc>  run one service's suite under coverage (html)"
	@echo "  migrate-<svc>   alembic upgrade head in one DB service (services do it at start)"
	@echo "  shell-<svc>     open a bash shell in one DB service container"
	@echo "  SERVICES    = $(SERVICES)"
	@echo "  DB_SERVICES = $(DB_SERVICES)"

version:  ## Show the build string and date every image would be stamped with
	@echo "HERD_BUILD=$(HERD_BUILD)"
	@echo "HERD_BUILD_DATE=$(HERD_BUILD_DATE)"

# Prints the gateway URL this checkout's stack serves (GATEWAY_URL above,
# derived from HERD_GATEWAY_BIND). Deliberately $(MAKE)-free, so `make -n
# gateway-url` stays a dry run.
gateway-url:  ## Show the https URL the gateway serves (from HERD_GATEWAY_BIND)
	@echo "$(GATEWAY_URL)"

# Prints `docs-only: <why>` or `full: <why>` for the diff from BASE to HEAD, with
# the same classifier CI's docs-only fast path uses (scripts/change_scope.py,
# docs/specs/DEVELOPMENT.md "CI, nightly, and CodeQL"). Use it to tell whether
# the commits made after a gated commit need the gate again:
# `make change-scope BASE=<gated commit>`. A gate builds from the working tree, so
# any uncommitted or untracked change (whatever `git status --porcelain` prints;
# an ignored file is not seen) is a full answer without a diff. It runs this
# checkout's copy of the script (CI runs the base commit's). Deliberately
# $(MAKE)-free.
change-scope:  ## Print docs-only or full for BASE=<ref> to HEAD: committed changes plus a clean working tree (CI's fast-path rule)
	@if [ -z "$(BASE)" ]; then echo "usage: make change-scope BASE=<ref>" >&2; exit 2; fi
	@if ! status=$$(git status --porcelain); then echo "full: could not read the working tree's status"; \
	elif [ -n "$$status" ]; then echo "full: the working tree has uncommitted or untracked changes"; \
	else python3 -I scripts/change_scope.py --base "$(BASE)"; fi

# Changelog fragments: each change adds one file under the fragment directory
# instead of a line under Unreleased (docs/specs/DEVELOPMENT.md, "Branch
# protection and releases"). `changelog` prints the Unreleased section as a release
# would assemble it and writes nothing; `changelog-release` is the release pull
# request's step that writes the fragments under the new version heading and
# deletes them. Both refuse a malformed fragment, naming its file.
changelog:  ## Print the Unreleased changelog section assembled from the fragments (writes nothing)
	@python3 -I scripts/changelog_fragments.py preview

changelog-release:  ## Release step: move the fragments under VERSION=X.Y.Z (DATE=YYYY-MM-DD, default today)
	@if [ -z "$(VERSION)" ]; then echo "usage: make changelog-release VERSION=X.Y.Z [DATE=YYYY-MM-DD]" >&2; exit 2; fi
	python3 -I scripts/changelog_fragments.py release --version "$(VERSION)" $(if $(DATE),--date "$(DATE)")

# The budget of product functions over the size limit (docs/specs/DEVELOPMENT.md,
# "Function size budget"). It records what shrank and prints what is left to do; it never
# writes a larger number and adds no function. Raising an entry is an edit by hand,
# with a reason in the same line.
function-budget:  ## Lower tests/unit/function_budget.txt to the present sizes of the listed functions (never raises one)
	@uv run --frozen python -I tests/unit/function_budget.py lower

# -- Audit (dependency / security) --------------------------------------------
#
# Audits installed dependencies for known vulnerabilities: pip-audit for the
# Python workspace (uses the dev-group pip-audit) and `npm audit` for the
# frontend. Advisory only; it does not fail the build by default. Run
# `make audit AUDIT_STRICT=1` to make either non-empty result a hard failure.

audit:  ## Audit Python and frontend deps for known vulnerabilities
	@echo "=== Python dependency audit (pip-audit) ==="
	@if [ -n "$$AUDIT_STRICT" ]; then \
		uv run pip-audit; \
	else \
		uv run pip-audit || echo "pip-audit reported findings (advisory; set AUDIT_STRICT=1 to fail)"; \
	fi
	@echo ""
	@echo "=== Frontend dependency audit (npm audit) ==="
	@if [ -n "$$AUDIT_STRICT" ]; then \
		cd frontend && npm audit; \
	else \
		cd frontend && npm audit || echo "npm audit reported findings (advisory; set AUDIT_STRICT=1 to fail)"; \
	fi

## --- Validation pipelines ---

# -- Master (full validation: lint + unit + build + integration + e2e) --
#
# master-quick is the fast iteration target: lint + unit tests + frontend + build.
# master is the full "one command validates everything" pipeline and brings up
# an ephemeral stack for integration + e2e before tearing it back down.
#
# `uv lock --check` runs BEFORE `uv sync`, as in ci.yml's backend-guards job: without
# --locked, `uv sync` rewrites a stale uv.lock in place, so the drift CI fails
# on would otherwise be repaired silently in the working tree and the gate would
# go green. tests/unit/test_gate_ci_parity_wiring.py pins the order.

master-quick:  ## Fast gate: lock check + format + lint + unit + frontend + build
	@echo ""
	@echo "=== Checking uv.lock is in sync (fails instead of rewriting it) ==="
	uv lock --check
	@echo ""
	@echo "=== Installing Python dependencies ==="
	uv sync --all-extras
	@echo ""
	@echo "=== Installing frontend dependencies ==="
	cd frontend && npm ci
	@echo ""
	@echo "=== Formatting Python ==="
	$(MAKE) format
	@echo ""
	@echo "=== Linting Python ==="
	uv run ruff check services/ $(ROOT_PY)
	@echo ""
	@echo "=== Checking herd-common's declared dependencies import on their own ==="
	$(MAKE) check-herd-common-closure
	@echo ""
	@echo "=== Linting frontend ==="
	cd frontend && npx eslint src tooling --max-warnings 0
	@echo ""
	@echo "=== Backend tests ($(words $(SERVICES)) services) ==="
	$(MAKE) test
	@echo ""
	@echo "=== Frontend tests ==="
	cd frontend && npm test
	@echo ""
	@echo "=== Building frontend ==="
	cd frontend && npm run build
	@echo ""
	@echo "=== Building Docker images ==="
	@if [ "$$BUILD_NO_CACHE" = "1" ]; then \
		docker compose build --no-cache; \
	else \
		docker compose build; \
	fi
	@echo ""
	@echo "=== master-quick complete ==="

master: gate-clean master-quick  ## Full gate: master-quick + live LDAP + live OIDC + gate stack contract/integration/e2e + LDAP-mode and OIDC-mode stack + Postgres-live suites
	@echo ""
	@echo "=== Live LDAP auth tests ==="
	$(MAKE) _gate-ldap-tests
	@echo ""
	@echo "=== Live OIDC auth tests ==="
	$(MAKE) _gate-oidc-tests
	@echo ""
	@echo "=== Starting ephemeral stack for integration + e2e ==="
	@# Always tear the stack down, even if integration or e2e fails. The stack runs on
	@# the AI mock (TEST_STACK_COMPOSE_FILE, issue #1408). A handled INT, TERM, or HUP sets
	@# sig, which the line checks before each phase and at its end: the line fails, and
	@# no phase after the one the signal landed in starts, save one whose check had
	@# already passed (see the comment above the everything recipe).
	@sig=0; trap '$(HUNG_UP_TERMINAL_TO_NULL); $(MAKE) _master-stack-down' EXIT; \
		trap 'sig=1; $(HUNG_UP_TERMINAL_TO_NULL); $(MAKE) _master-stack-down' INT TERM HUP; \
		export COMPOSE_FILE=$(TEST_STACK_COMPOSE_FILE); \
		[ "$$sig" = 0 ] && $(MAKE) _master-stack-up && \
		[ "$$sig" = 0 ] && $(MAKE) _master-wait-healthy && \
		[ "$$sig" = 0 ] && echo "" && echo "=== Contract tests ===" && \
		$(MAKE) test-contract && \
		[ "$$sig" = 0 ] && echo "" && echo "=== Integration tests ===" && \
		$(MAKE) test-integration COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \
		[ "$$sig" = 0 ] && echo "" && echo "=== E2E tests ===" && \
		$(MAKE) test-e2e COMPOSE_PROJECT_NAME=$(GATE_PROJECT) E2E_MARK_EXPR= && \
		[ "$$sig" = 0 ] && echo "" && echo "=== LDAP-mode stack tests (gate auth switched to LDAP) ===" && \
		$(MAKE) _gate-ldap-stack-tests COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \
		[ "$$sig" = 0 ] && echo "" && echo "=== OIDC-mode stack tests (gate auth switched to OIDC) ===" && \
		$(MAKE) _gate-oidc-stack-tests COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \
		[ "$$sig" = 0 ] && echo "" && echo "=== Postgres-live suites (every services/*/tests/*_live_pg.py, real Postgres) ===" && \
		$(MAKE) _gate-pg-live-tests && \
		[ "$$sig" = 0 ]
	@echo ""
	@echo "=== master complete: gate stack torn down; dev stack stopped ('make up' restores it) ==="

# -- Master (clean-image variant) ---------------------------------------------
#
# Same as `make master` but first removes this checkout's dev and gate compose
# images, then builds both image sets with `--no-cache` so no BuildKit layer
# cache is reused: master-quick's dev-project `docker compose build` through
# BUILD_NO_CACHE=1, and the gate stack's own images through GATE_NO_CACHE=1
# (_master-stack-up runs `$(GATE_COMPOSE) build --no-cache` before its
# `up -d --build`, which then finds every layer fresh). Unrelated Docker images
# and unrelated build cache on the machine are untouched.

# Removes this checkout's compose images and prunes dangling layers, so the
# next `make up` or `make build` rebuilds from scratch. Images are selected by
# the `com.docker.compose.project` label compose stamps on every image it
# builds, once for the dev project (COMPOSE_PROJECT_NAME from the environment,
# else DEV_PROJECT; this equals compose's own name only for a directory name of
# letters, digits, and dashes with no COMPOSE_PROJECT_NAME in `.env`, since
# compose keeps `_` and drops `.` where DEV_PROJECT turns both into `-`) and
# once for the gate project. A name
# pattern was used before and was both too wide and too narrow: `herd-*` also
# matched the NOS lab's built image (`herd-nos-test-frr`, project
# herd-nos-test) and every other checkout's images, and missed a checkout whose
# directory name does not start with "herd". Internal helper for
# master-clean; the test labs, other checkouts' images, and unrelated images on
# the host are left untouched.
_clean-images:
	@echo ""
	@echo "=== Removing HERD compose images ==="
	-docker compose --profile e2e down --remove-orphans
	-$(GATE_COMPOSE) --profile e2e down -v --remove-orphans
	@dev=$${COMPOSE_PROJECT_NAME:-$(DEV_PROJECT)}; \
		ids=$$( (docker images -q --filter "label=com.docker.compose.project=$$dev"; \
			docker images -q --filter "label=com.docker.compose.project=$(GATE_PROJECT)") | sort -u); \
		if [ -n "$$ids" ]; then \
			echo "$$ids" | xargs -r docker rmi -f; \
		else \
			echo "No HERD images to remove."; \
		fi
	@echo ""
	@echo "=== Pruning dangling images ==="
	-docker image prune -f

master-clean: _clean-images  ## master with this checkout's dev and gate images rebuilt --no-cache
	@BUILD_NO_CACHE=1 GATE_NO_CACHE=1 $(MAKE) master

# -- Everything (full prod-grade gate: master + coverage + stress + fail-on-dirty) --
#
# Differences from `master`:
#   - `ruff format --check` instead of `ruff format` (no source mutation).
#   - Runs backend and frontend tests under coverage (master skips coverage); the
#     backend suites run at once (_gate-backend-coverage, under Coverage below).
#   - Runs the ci.yml checks master does not (tests/unit/test_gate_ci_parity_wiring.py
#     pins each one): `uv lock --check` before `uv sync` (master-quick has that
#     one too), a second frontend run under TZ=America/Los_Angeles
#     (test-frontend-tz), the package-lock.json sync check after the frontend
#     build, and the image-versus-lock check on the freshly built
#     ai-orchestrator image (check-image-lock).
#   - After seeding the gate stack, runs e2e via test-e2e-seeded (issue #629):
#     the first e2e pass runs against an unseeded stack and, since issue #1307,
#     only the tests marked empty_stack (E2E_MARK_EXPR=empty_stack); this second
#     pass runs the whole suite against the now-seeded stack and fails the phase
#     on any skip. master has no seed phase, so its one e2e pass stays the whole
#     suite.
#   - Adds headless locust stress test after e2e.
#   - Runs the NOS lab dialect tier (nos-test-dialect) after the live LDAP
#     phase and before frontend coverage; `master` does not run it.
#   - On SUCCESS the gate stack is left RUNNING and seeded (a live,
#     freshly-validated stack at the gateway URL, `make gateway-url`); `make gate-down` stops
#     it, and the next gate run's gate-clean purges it anyway, so every gate
#     is still born fresh. On failure the stack is torn down as before.
# Everything stops on first failure; failure teardown is trapped. The stack line's
# EXIT trap tears the gate stack down whenever the line ends without `ok=1`. Its
# signal trap (one trap for INT, TERM, and HUP) tears it down when one of those signals
# reaches the shell, so a SIGINT, a SIGTERM, or a SIGHUP sent to the gate's process
# group during the line tears down twice, once from that trap and once from the EXIT
# trap. A closed terminal or a dropped SSH session sends SIGHUP to its foreground
# process group. dash, make's /bin/sh on Ubuntu, runs no EXIT trap when a signal it
# does not trap kills it, so before the signal trap covered HUP (issue #1999) a closed
# session left the gate stack up. The terminal has hung up by then and refuses every
# write, so both traps first point the shell's output at the null device
# (HUNG_UP_TERMINAL_TO_NULL, below), and the teardown runs to its end however its
# commands treat a failed write. SIGQUIT stays untrapped by decision (stop guidance:
# docs/specs/DEVELOPMENT.md): under dash it ends the line with no teardown. A gate
# started with SIGINT ignored (the detached start from a shell without job control,
# docs/specs/DEVELOPMENT.md) has no INT trap, since a shell cannot trap a signal ignored
# on entry: there a SIGINT tears nothing down and stops neither make nor the shell,
# and a SIGTERM still tears down twice. In the same way a gate started with SIGHUP
# ignored (`nohup`) has no HUP trap, and a SIGHUP stops neither make nor the shell.
# `teardown` is 3 once the signal trap has claimed a teardown and before it
# starts it; 1 from the expansion of the teardown command's own arguments
# (`GATE_TEARDOWN_MARK=$((teardown = 1))`, a make variable nothing reads) until that
# teardown has returned and the next command, or the first inner run of the trap after
# it, sets 2. As a command-line variable of the sub-make, `GATE_TEARDOWN_MARK=1` still
# reaches MAKEFLAGS and the environment of every command _master-stack-down runs,
# docker compose's included, and none of them reads it. The line sets `teardown` to 0
# first, so a `teardown` in the environment, where a command-line `teardown=2` would
# put it, cannot change it. On entry, the signal trap sets `teardown` to 2 when
# it is 1 and `$?` is 0 (the teardown just returned 0), and starts a teardown only when
# `ok` is not 1 and either none has been claimed (0) or the one that just returned
# exited non-zero (1, and `$?` is not 0).
# Every command of _master-stack-down is `-`-prefixed, so it exits non-zero only when
# a signal cuts it short or make itself fails (GNU make exits non-zero at its end when
# it could not write its own output, which the traps' redirection prevents on a
# hung-up terminal). So after any sequence of
# SIGINTs, SIGTERMs, and SIGHUPs that stops, the last teardown started runs to its end
# (a signal that kills a running teardown, the EXIT trap's included, starts it
# again), and after a green run (`ok` is 1) neither trap starts one. A signal that
# reaches the shell once `teardown` is no longer 0 starts no teardown of its own
# unless it lands right after a teardown that exited non-zero by itself. That rule
# matters because a SIGTERM to the gate's process group reaches the shell twice, from
# the signal and from make, which sends a SIGTERM it gets on to its running recipe line
# (a SIGINT or a SIGHUP it sends on to none): when make's copy landed after the shell
# had begun its trap, a trap that tore down on every delivery tore the stack down a
# third time.
# dash and bash both run a trap again, inside the trap already running, for a signal
# that arrives while it runs, and that inner run reads `$?` as the status of the
# command just before it; but inside a trap, dash hands the second of two trap runs in
# a row, and a command that a trap run follows, the status found on entry to the
# outermost trap, not the last command's. So the signal trap decides in its first
# command, the `case` word, which reads `$?`, `ok` and `teardown` and sets `teardown`
# in one arithmetic expansion; `teardown` is 1 only once a teardown has started, with no
# command between setting it and starting the teardown, and the first inner run after
# that teardown returns, the one that reads its real status, settles it: it starts it
# again or sets 2. A later inner run finds 3 or 2 and starts nothing, whatever `$?` it
# is handed. The EXIT trap chooses its branch with a `case` on `ok`, not an `if` on a
# test: under dash a signal handled right after `[ "$ok" != 1 ]` handed the `if` the
# exit status, which tore a green run's stack down and skipped the teardown of a failed
# one. The trap used to copy `$?` into a variable and test it in later commands: an
# inner run between the two overwrote the copy with 0 and neither run started the
# teardown again, so a teardown the first signal had cut short never ran to its end and
# the stack stayed up (issue #1949). Then it claimed with `teardown` 1 in its `case`
# word, and an inner run between the word and the teardown read 1 with `$?` still the
# status the trap had found and started a third teardown; then it claimed with 3 and set
# 1 as a command of its own, and under dash two signals handled after a teardown that
# returned 0 started a third, the second inner run reading the trap's entry status.
# The line holds no subshell and must not: under bash, a group signal that reaches a
# `( ... )` subshell of the line before the subshell has reset its traps runs the
# signal trap in that subshell, on its own copy of `teardown`, and starts one more
# teardown than the rule above allows.
# The signal trap also sets `sig`, and the line checks `sig` before every phase
# and once more after `ok=1`. The shell runs a trap only once the command it waits on
# has ended, so a signal that reaches the shell alone (a SIGTERM to the gate's make
# alone does: make sends it on) lets the running phase end. Without the check the `&&`
# chain then went on with the next phase against the stack the trap had torn down and,
# after the last phase, set `ok=1`, exited 0, and printed the closing banner over that
# stack. Now no phase starts after the one the signal landed in, `ok` ends at 0, the
# EXIT trap tears down, and the line exits 1. dash and bash also run a pending trap
# between the commands of an `&&` list, so a signal handled just after a check passed
# lets the one step that check guards start (its header, when it has one, is echoed
# between the two); the next check then fails the line, so the line fails either way
# and no later phase starts. The last check comes after `ok=1`, not before it: a signal
# handled between the two finds `ok=1` and tears nothing down, then the check sets `ok`
# back to 0 and fails the line, and the EXIT trap tears down. So a run whose stack a
# trap tore down never exits 0, and only a signal handled after that last check tears
# nothing down: the line has passed and the stack stays up. The trap sets the flag and
# does not `exit`, so the teardown rule above is unchanged. master, _gate-ldap-tests,
# _gate-oidc-tests, nos-test-dialect, and nos-test-feature check `sig` the same way
# (their traps tear down on every exit, so a signal handled after their last check
# leaves what a passing run leaves); _gate-ldap-stack-tests and _gate-oidc-stack-tests
# end in their `restore` trap, which exits 1 when it ran for a signal after a step that
# passed. The tests in tests/unit/test_gate_summary.py run these traps, and run the
# eight recipes (the everything and master stack lines from their traps on) over
# stubbed steps, signalling each step in turn.

# A closed terminal or a dropped SSH session hangs up the terminal: from then on every
# write to it fails (EIO). A cleanup that writes there can stop short: a recipe line
# with no `-` prefix whose `echo` fails ends its recipe, and a command that treats a
# failed write as fatal ends early. So every trap of the eight trap lines (the two
# stack lines, _gate-ldap-tests, _gate-oidc-tests, nos-test-dialect, nos-test-feature,
# and the `restore` function of _gate-ldap-stack-tests and _gate-oidc-stack-tests)
# runs this right before it starts its cleanup, and the cleanup, with every command
# it starts, writes where the shell now points. For each of stdout and stderr that is
# a character device but not a working terminal (`test -t` asks the terminal for its
# modes, which a hung-up one refuses), it points the shell at the null device for the
# rest of its run (issue #1999). A live terminal, a log file, and a pipe (the summary
# runner's, which keeps reading after its own writes fail) stay as they are, so a
# signal with the terminal still open prints what it printed before, and a detached
# run's log keeps every line; only output that had nowhere to go is dropped.
# `command exec`, so a redirection that fails leaves the shell running.
# Without /dev/fd (a system that lacks it) nothing changes. docker compose itself was
# never run on a hung-up terminal here; with its output on the null device, whether it
# would stop on a failed write no longer matters.
# The tests run in a command substitution and the shell chooses with a `case` on what
# it printed, never with `||` on a test's status in the trap's own shell (issue #2046):
# under dash, a signal the shell handles right after a command inside a trap runs the
# trap again, and the command's status then reads as the status found on entry to the
# outermost trap, so `[ ! -c /dev/fd/1 ] || command exec >/dev/null` pointed a log
# file or the summary runner's pipe at the null device whenever a signal landed there,
# and every teardown line after it was lost. (That make's own copy of a group SIGTERM,
# late on a loaded host, is what landed there in the CI runs is inferred from their
# logs and reproduced by delaying that copy.) The substitution's shell has no traps, so
# its statuses are the tests' own; a signal that ends it can only leave out a stream it
# had not yet found hung up. Its own stdout is the substitution's pipe, so the brace
# group around it duplicates the trap shell's stdout onto descriptor 9 (`9>&1`), and the
# stdout test reads descriptor 9. A duplicate, never a reopen: a live terminal that the
# shell's user may not open, or one in exclusive mode, still tests as a terminal. No
# other recipe here uses descriptor 9, and the group gives back whatever the shell held
# there. With stdout closed the duplicate fails: the shell prints its redirection error
# on stderr, skips the group, and points neither stream away.
HUNG_UP_TERMINAL_TO_NULL := hung_up=; { hung_up=$$([ -t 9 ] || [ ! -c /dev/fd/9 ] || echo 1; [ -t 2 ] || [ ! -c /dev/fd/2 ] || echo 2); } 9>&1; case $$hung_up in *1*) command exec >/dev/null;; esac; case $$hung_up in *2*) command exec 2>/dev/null;; esac

# Set EVERYTHING_LOAD=0 (or use everything-noload) to skip the locust load
# test. The seed still runs (the stack left behind should be usable either
# way); only the load-test tail is skipped.
EVERYTHING_LOAD ?= 1

everything: gate-clean  ## Full gate: CI checks + coverage + live LDAP + live OIDC + NOS dialect + stack phases + seed + seeded e2e + load; leaves the seeded gate stack up
	@echo ""
	@echo "=== Checking uv.lock is in sync (fails instead of rewriting it) ==="
	uv lock --check
	@echo ""
	@echo "=== Installing Python dependencies ==="
	uv sync --all-extras
	@echo ""
	@echo "=== Installing frontend dependencies ==="
	cd frontend && npm ci
	@echo ""
	@echo "=== Checking Python formatting (fail on dirty) ==="
	uv run ruff format --check services/ $(ROOT_PY)
	@echo ""
	@echo "=== Linting Python ==="
	uv run ruff check services/ $(ROOT_PY)
	@echo ""
	@echo "=== Checking herd-common's declared dependencies import on their own ==="
	$(MAKE) check-herd-common-closure
	@echo ""
	@echo "=== Linting frontend ==="
	cd frontend && npx eslint src tooling --max-warnings 0
	@echo ""
	@echo "=== Backend tests with coverage ($(words $(SERVICES)) services) ==="
	$(MAKE) _gate-backend-coverage
	@echo ""
	@echo "=== Live LDAP auth tests ==="
	$(MAKE) _gate-ldap-tests
	@echo ""
	@echo "=== Live OIDC auth tests ==="
	$(MAKE) _gate-oidc-tests
	@echo ""
	@echo "=== NOS lab dialect tests (real SR Linux and FRR, no stack) ==="
	$(MAKE) nos-test-dialect
	@echo ""
	@echo "=== Frontend tests with coverage ==="
	$(MAKE) coverage-frontend
	@echo ""
	@echo "=== Frontend tests in a non-UTC time zone ==="
	$(MAKE) test-frontend-tz
	@echo ""
	@echo "=== Building frontend ==="
	cd frontend && npm run build
	@echo ""
	@echo "=== Checking package-lock.json is in sync ==="
	cd frontend && npm install && git diff --exit-code -- package-lock.json
	@echo ""
	@echo "=== Building Docker images ==="
	docker compose build
	@echo ""
	@echo "=== Checking the ai-orchestrator image matches uv.lock ==="
	$(MAKE) check-image-lock
	@echo ""
	@echo "=== Starting ephemeral stack for integration + e2e + load ==="
	@ok=0; teardown=0; sig=0; trap 'case $$ok in 1) ;; *) $(HUNG_UP_TERMINAL_TO_NULL); $(MAKE) _master-stack-down GATE_TEARDOWN_MARK=$$((teardown = 1)); teardown=2;; esac' EXIT; \
		trap 'case $$(( (teardown == 1 && $$? == 0 && (teardown = 2) && 0) || (ok != 1 && (teardown == 0 || (teardown == 1 && $$? != 0)) && (teardown = 3)) )) in 1) $(HUNG_UP_TERMINAL_TO_NULL); $(MAKE) _master-stack-down GATE_TEARDOWN_MARK=$$((teardown = 1)); teardown=2;; esac; sig=1' INT TERM HUP; \
		export COMPOSE_FILE=$(TEST_STACK_COMPOSE_FILE); \
		[ "$$sig" = 0 ] && $(MAKE) _master-stack-up && \
		[ "$$sig" = 0 ] && $(MAKE) _master-wait-healthy && \
		[ "$$sig" = 0 ] && echo "" && echo "=== Contract tests ===" && \
		$(MAKE) test-contract && \
		[ "$$sig" = 0 ] && echo "" && echo "=== Integration tests ===" && \
		$(MAKE) test-integration COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \
		[ "$$sig" = 0 ] && echo "" && echo "=== E2E tests (unseeded, empty_stack only) ===" && \
		$(MAKE) test-e2e COMPOSE_PROJECT_NAME=$(GATE_PROJECT) E2E_MARK_EXPR=empty_stack && \
		[ "$$sig" = 0 ] && echo "" && echo "=== LDAP-mode stack tests (gate auth switched to LDAP) ===" && \
		$(MAKE) _gate-ldap-stack-tests COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \
		[ "$$sig" = 0 ] && echo "" && echo "=== OIDC-mode stack tests (gate auth switched to OIDC) ===" && \
		$(MAKE) _gate-oidc-stack-tests COMPOSE_PROJECT_NAME=$(GATE_PROJECT) OIDC_STACK_LOAD=$(EVERYTHING_LOAD) && \
		[ "$$sig" = 0 ] && echo "" && echo "=== Postgres-live suites (every services/*/tests/*_live_pg.py, real Postgres) ===" && \
		$(MAKE) _gate-pg-live-tests && \
		[ "$$sig" = 0 ] && echo "" && echo "=== Seeding gate stack ===" && \
		$(MAKE) _everything-seed && \
		[ "$$sig" = 0 ] && echo "" && echo "=== E2E tests (seeded, no skips allowed) ===" && \
		$(MAKE) test-e2e-seeded COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \
		[ "$$sig" = 0 ] && if [ "$(EVERYTHING_LOAD)" != "0" ]; then \
			echo "" && echo "=== Load / stress tests ===" && \
			$(MAKE) test-load; \
		else \
			echo "" && echo "=== Skipping load tests (EVERYTHING_LOAD=0) ==="; \
		fi && \
		[ "$$sig" = 0 ] && $(MAKE) test-e2e-stop COMPOSE_PROJECT_NAME=$(GATE_PROJECT) && \
		[ "$$sig" = 0 ] && echo "" && echo "=== Draining purpose classification on the AI mock (each suggestion it makes is dismissed) ===" && \
		$(MAKE) _gate-purpose-drain && \
		[ "$$sig" = 0 ] && echo "" && echo "=== Checking no ended reservation waits for purpose classification (still on the AI mock) ===" && \
		$(MAKE) _gate-purpose-check && \
		[ "$$sig" = 0 ] && echo "" && echo "=== Taking the stack off the AI mock (the stack left up uses .env's provider) ===" && \
		$(MAKE) _gate-ai-mock-off && \
		[ "$$sig" = 0 ] && echo "" && echo "=== Reporting what .env's provider may still classify (a reading, never fails the gate) ===" && \
		$(MAKE) _gate-purpose-report && \
		ok=1 && if [ "$$sig" != 0 ]; then ok=0; false; fi
	@echo ""
	@echo "=== everything complete: gate stack left running and seeded at $(GATEWAY_URL_TO_OPEN) ==="
	@echo "    It holds host ports 80 and 443, so 'make up' refuses to start the dev stack while it runs."
	@echo "    make gate-down   stop it and purge its database (then 'make up' restores the dev stack)"

everything-noload:  ## everything minus the load-test tail (stack still seeded and left up)
	$(MAKE) everything EVERYTHING_LOAD=0

# The release gate plus a summary (issue #1664). It wraps `everything`; it is not a
# copy of it. scripts/gate_summary.py runs `$(SUBMAKE) everything` as one child
# process in a session of its own, passes every byte of its output through
# unchanged, and then prints each phase with its status, wall time, and test counts,
# the locust figures, and the total time, with the failing phase named first on a
# red run. It exits with the gate's own status (128 plus N when the gate died by
# signal N), so this target fails exactly when `everything` does, and it sends a
# SIGINT, SIGTERM, SIGHUP, or SIGQUIT it gets on to the gate's whole process group
# (stop guidance: docs/specs/DEVELOPMENT.md). A copy of the recipe would have to be kept
# in step by hand, and the guards that pin the gate's shape read only `master` and
# `everything`, so a copy would run unguarded; tests/unit/test_gate_summary_wiring.py
# keeps the script's phase table and this recipe in step with `everything`.
# The `everything` recipe is unchanged; ROOT_PY lists the script, so the format and
# lint phases, `make lint`, and `make format` cover it.
# No prerequisite: `everything` runs gate-clean itself. `$(SUBMAKE)`, not
# `$(MAKE)`, so `make -n everything-withsummary` prints the command and starts
# nothing; for the same reason make passes the inner make no jobserver, so
# `make -j everything-withsummary` warns `jobserver unavailable: using -j1` and runs
# the gate serially. `python3 -I`, not `uv run`: `uv run` syncs the environment, and
# can rewrite uv.lock, before the gate's own `uv lock --check`; the script is stdlib
# only (Python 3.10 or newer). Command-line variables reach the gate through
# MAKEFLAGS, so `make everything-withsummary EVERYTHING_LOAD=0` runs the no-load gate.
everything-withsummary:  ## everything, then a summary of each phase (tests, wall time), the load figures, and the total time
	python3 -I scripts/gate_summary.py run -- $(SUBMAKE) everything

# Public name for stopping a gate stack that a successful `make everything`
# left running (master always tears its stack down itself). After gate-down,
# `make up` restores the dev stack with its data. Every gate run, pass or
# fail, leaves the dev stack stopped (gate-clean stops it first), so `make up`
# is the way back after a failed gate too.
gate-down: _master-stack-down  ## Stop and purge the gate stack an `everything` run left up

# Image-versus-lock check (issue #593), the same shape as ci.yml's backend
# job steps "Build representative image (ai-orchestrator)" and "Assert image
# matches uv.lock": diff the ai-orchestrator image's installed packages against
# the lock export its Dockerfile installs from. It reads the image this
# checkout's `docker compose build` tagged (the name comes from `docker compose
# config --images`, so it follows COMPOSE_PROJECT_NAME the way the build did;
# the grep drops the dependency images config also lists) and runs it twice as
# a throwaway container with no stack, network, or volume: `pip list` for what
# it installed, `pip inspect` for the marker environment the lock's markers are
# evaluated against. ci.yml builds the image with a plain `docker build`; the
# Dockerfile and build context are the same. The EXIT trap removes the temporary
# directory; HUP, INT, PIPE, and TERM remove it too and exit 1 (the shape of
# scripts/make_certs.sh), so under dash, which runs no EXIT trap when a signal it does
# not trap kills it, a signal removes the directory too. The signal trap removes it
# itself, not only through the EXIT trap its `exit` runs: a signal handled inside the
# EXIT trap before its `rm` (make's own copy of a group SIGTERM landing late, for one)
# runs the signal trap there, and that trap's `exit` ends the EXIT trap at once
# (issue #2046).
check-image-lock:  ## Check the built ai-orchestrator image installs exactly what uv.lock pins (run make build first)
	@img=$$(docker compose config --images ai-orchestrator 2>/dev/null | grep -e '-ai-orchestrator$$' | head -1); \
		echo "Image: $${img:-none found, run make build first}"; \
		tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; trap 'rm -rf "$$tmp"; exit 1' HUP INT PIPE TERM; \
		[ -n "$$img" ] && \
		uv export --frozen --package herd-ai-orchestrator --no-hashes \
			--no-emit-workspace --no-default-groups --no-header --no-annotate \
			> "$$tmp/lock-export.txt" && \
		docker run --rm "$$img" pip list --format=freeze > "$$tmp/image-installed.txt" && \
		docker run --rm "$$img" pip inspect > "$$tmp/image-inspect.json" && \
		uv run --frozen python scripts/check_image_matches_lock.py \
			"$$tmp/lock-export.txt" "$$tmp/image-installed.txt" \
			--image-inspect "$$tmp/image-inspect.json" \
			--allow herd-ai-orchestrator --allow herd-common --allow pip

## --- Seeding ---

# Seeds the running stack via the seedtools package (issue #791): users, drivers,
# templates, devices, ports, L1/L2 switches, cabling, device/user groups, 6
# isolated demo devices, and 60 demo lab topologies (50 valid + 10 deliberately
# invalid). Every subcommand is re-runnable and skips resources that already
# exist.
#
# Credential resolution lives in seedtools/client.py, in one place for every
# subcommand (highest priority first): SEED_EMAIL / SEED_PASSWORD, then
# SUPERADMIN_EMAIL / SUPERADMIN_PASSWORD from the environment, then the same
# SUPERADMIN_* keys read from .env (parsed line by line, not sourced, so an
# unquoted placeholder value elsewhere in .env cannot break the run), then a
# generic admin@example.com placeholder. A missing .env is not an error: a stack
# bootstrapped with default creds still seeds.
#
# SEED_FRR=1 and SEED_NOS=1 keep their meaning here and layer the FRR
# live-config demo and the NOS test lab onto the full population; `make seed-frr`
# and `make seed-nos` stage just those pieces.
_everything-seed:
	@if [ ! -f .env ]; then \
		echo "No .env found; relying on shell SEED_*/SUPERADMIN_* or the seedtools defaults."; \
	fi
	uv run python -m seedtools full

# Public alias so `make seed` works against an already-running stack. It ends with
# three lines for a first look: the address (GATEWAY_URL_TO_OPEN, so the stack's own
# under STACK, the bind address when HERD_GATEWAY_BIND is set, and on a loopback
# address the hint for a reader on another machine), one seeded topology to
# open, and one demo sign-in, the scadmin account the seed's ACL fixtures create and
# print (seedtools/acl_fixtures.py). The gate's seed runs _everything-seed alone, so
# its log is unchanged. tests/unit/test_gateway_ports_guard.py pins the three lines and
# tests/unit/test_extra_stack.py the address under STACK.
seed: _everything-seed  ## Seed a running stack with demo users, devices, cabling, and topologies
	@echo ""
	@echo "HERD is at $(GATEWAY_URL_TO_OPEN)"
	@echo "Open first: Topology, then search for Point-to-Point Link and open it"
	@echo "Demo sign-in: scadmin@herd.dev / scadmin123 (admin, sees all)"

# The two lab demos on their own, against an already-seeded stack: what the
# retired scripts/seed_frr_demo.sh and scripts/seed_nos_lab.sh wrapped. Both are
# idempotent; `python -m seedtools frr --full` / `nos --full` layer the demo onto
# a full population instead.
seed-frr:  ## Seed a running stack with the FRR live-config demo (the two slice1 lab routers)
	uv run python -m seedtools frr

seed-nos:  ## Seed a running stack with the NOS test lab (real SR Linux + FRR lab nodes)
	uv run python -m seedtools nos

# The user manual's sample data (seedtools/manual.py), layered on `make seed`: the
# rows the manual's real screenshots photograph that the standard seed does not make,
# one STORY of eight pieces (user2's ACTIVE "HA failover regression" reservation for
# the detail modal figure, the story's simulated gear, user2's topologies and a
# live-edited booking, more bookings, a Purpose Review queue, notifications, an empty
# account, saved list settings). Idempotent and honest about time: a week-long booking
# is reused while a day or more of it is left and otherwise ended and booked afresh;
# a piece books from, ends, edits, or dismisses only rows a marker of the story names
# (a story topology's marker is on its canvas), and a row of a story name that no
# marker names stops the run before anything is written to it. A rerun that finds
# everything in place sends no write besides its sign-ins. Run it after `make seed`
# and before `make manual-screenshots`; it refuses an unseeded stack. Under STACK it
# seeds that stack (SEED_BASE_URL is the stack's; from a checkout with no `.env`, give
# HERD_GATEWAY_BIND and the superadmin's credentials, docs/specs/DEVELOPMENT.md).
# SEED_MANUAL_ARGS passes options, e.g. SEED_MANUAL_ARGS="--only reservation-detail";
# under STACK it may carry only --only options.
seed-manual:  ## Add the user manual's sample data to a running seeded stack (after make seed)
	uv run python -m seedtools manual $(SEED_MANUAL_ARGS)

# -- Gate stack helpers (internal, used by master, everything, and gate-down) --

# The gate a person ran, for the guard's "then run 'make ...'" remedy (issue #2326). The
# guard runs in a make below that one (`make everything-withsummary` reaches it through
# the summary script and two more makes), so the outermost make (MAKELEVEL 0) takes the
# name from its own goals, whatever the environment holds, and every make under it
# inherits it. Only names in GATE_TARGETS are ever taken, so nothing else from the
# environment reaches the recipe. Variables given on the command line are not repeated.
# It is empty when `make _master-stack-up` is run by itself; that refusal names it.
GATE_TARGETS := master master-clean everything everything-noload everything-withsummary
override HERD_GATE_GOAL := $(or $(filter $(GATE_TARGETS),$(if $(filter-out 0,$(MAKELEVEL)),$(HERD_GATE_GOAL))),$(filter $(GATE_TARGETS),$(MAKECMDGOALS)))
export HERD_GATE_GOAL

# HERD_STACK_PORT_BASE is cleared: only `make stack-up` has a base, and one left in the
# environment would end a gate's refusal with the `make stack-up` line.
_assert-gate-ports-free:
	@HERD_STACK_PORT_BASE= HERD_GATE_PROJECT="$(GATE_PROJECT)" HERD_GATEWAY_HOST="$(GATEWAY_HOST)" HERD_GATEWAY_URL_HINT="$(GATEWAY_URL_HINT)" HERD_GATEWAY_HTTP_PORT="$(GATEWAY_HTTP_PORT)" HERD_GATEWAY_HTTPS_PORT="$(GATEWAY_HTTPS_PORT)" sh scripts/check_gateway_ports_free.sh "$(GATE_PROJECT)" "run 'make $(or $(HERD_GATE_GOAL),_master-stack-up)'"

# GATE_NO_CACHE=1 (set by master-clean) builds the gate project's images with
# --no-cache first; `up --build` then reuses those fresh layers.
#
# The gateway ports guard runs first. By the time this target runs, `gate-clean`
# has stopped this checkout's dev stack and purged this checkout's stale gate
# project, so only a FOREIGN stack can trip it: another checkout's dev stack or
# its seeded gate stack. Without the guard this gate's Traefik could not bind,
# and the seed, integration, and e2e phases (all addressed to $(GATEWAY_URL))
# would run against that other, serving stack and write into its database.
_master-stack-up: _assert-gate-ports-free _assert-init-files-readable certs
	@if [ "$$GATE_NO_CACHE" = "1" ]; then $(GATE_COMPOSE) build --no-cache; fi
	$(GATE_COMPOSE) up -d --build

_master-wait-healthy:
	@echo "Waiting for stack to report healthy..."
	@TIMEOUT=180; START=$$(date +%s); ELAPSED=0; \
		until curl -skf $(GATEWAY_URL)/api/auth/health > /dev/null 2>&1; do \
			NOW=$$(date +%s); ELAPSED=$$((NOW - START)); \
			if [ $$ELAPSED -gt $$TIMEOUT ]; then \
				echo "Timed out after $${TIMEOUT}s waiting for stack"; exit 1; \
			fi; \
			sleep 2; \
		done; \
		echo "Stack healthy after $${ELAPSED}s"

# Every command `-`-prefixed: a teardown goes on past a failed command, and a banner
# that cannot be written (a hung-up terminal, issue #1999) ends nothing.
_master-stack-down:
	-@echo ""
	-@echo "=== Tearing down ephemeral gate stack ==="
	-$(MAKE) test-e2e-stop COMPOSE_PROJECT_NAME=$(GATE_PROJECT)
	-$(GATE_COMPOSE) --profile e2e down -v --remove-orphans

# The end of a successful `everything` (issue #1408): the gate stack it leaves up
# serves the demo, so its ai-orchestrator and reservations are recreated from the two
# compose files `make up` reads (explicit -f wins over the phase's COMPOSE_FILE),
# taking `.env`'s AI provider again, and the ai-mock container, no service of those
# files, is removed as an orphan. The recreated reservations runs its purpose sweep
# every 5 seconds, the literal docker-compose.override.yml pins, whatever `.env`'s
# PURPOSE_CLASSIFY_INTERVAL_SECONDS says, and once at its startup. That is why
# `_gate-purpose-drain` and `_gate-purpose-check` run just before this step (issue
# #2076). A failed run needs none of this: _master-stack-down removes the whole
# stack, ai-mock included (an orphan to a `down` without the mock file, a service to
# one with it). `--wait` returns only once both recreated services are healthy, and
# fails the recipe (so `everything` fails) when one is not within 120 seconds.
_gate-ai-mock-off:
	$(GATE_COMPOSE) -f docker-compose.yml -f docker-compose.override.yml up -d --no-deps --remove-orphans --wait --wait-timeout 120 ai-orchestrator reservations

# The purpose-classification backlog of a gate (issue #2076). During the stack phase
# reservations sweeps once a day (docker-compose.ai-mock.yml), so every reservation the
# suites end waits, stamped, for a suggestion, and the provider `.env` names would
# classify them all once `_gate-ai-mock-off` has run. scripts/purpose_drain.py (its
# docstring has the rules) works through product routes only. `everything` runs:
# - `_gate-purpose-drain`, while the ai-orchestrator is still on the mock: refuses
#   unless GET /api/ai/status reports the mock's model, then, in passes until a
#   listing finds nothing to do (at most 5 passes), runs Classify now on every ended
#   reservation it lists with no suggestion and dismisses each suggestion it gets, so
#   the Purpose Review page does not list them; a suggestion that existed before the
#   step saw its row is never touched. It prints one line of counts and fails (so
#   `everything` fails) when a row is left, the passes run out, or its 900-second
#   bound runs out.
# - `_gate-purpose-check`, still on the mock: fails when an ended reservation has no
#   suggestion. Its read follows the drain's last listing by seconds; only a
#   reservation that ends in between can fail it.
# - `_gate-ai-mock-off`, above.
# - `_gate-purpose-report`, after the switch: prints the ended reservations with no
#   suggestion and the reservations not ended, by status, and never fails the gate
#   (its recipe line starts with `-`, and the script exits 0 in this mode). A
#   reservation that has not ended when `_gate-purpose-check` reads, a few
#   seconds before the switch, ends later and is then classified by
#   `.env`'s provider: with SEED_FRR=1 the FRR demo's 8-hour reservation, and a
#   load-phase reservation of a locust that was killed before it could release it (it
#   ends 5 to 9 minutes after its create). The report's `not ended` count is the number
#   of live rows at its reading.
# `gate-purpose-drain`, by hand, for a gate stack that an older `everything` left up:
# puts this checkout's gate stack's ai-orchestrator on the mock (the three compose
# files, ai-mock and ai-orchestrator only, so reservations keeps its 5-second sweep,
# which then classifies on the mock too), then runs the same four steps. It is not
# scoped to gate rows: every ended reservation on that stack with no suggestion is
# classified on the mock and dismissed, a demo reservation that ended after the gate
# included, and such a row is then never classified by `.env`'s provider. A row the
# 5-second sweep classifies before the drain lists it keeps its mock suggestion
# undismissed. A drain or check that fails stops the target there with the stack
# still on the mock; `make _gate-ai-mock-off` puts it back on `.env`'s provider.
# Each step signs in once, as the seed does (seedtools/client.py), at the seed's base
# URL (HERD_BASE_URL, which this Makefile exports, unless SEED_BASE_URL is set).
_gate-purpose-drain:
	uv run python scripts/purpose_drain.py drain

_gate-purpose-check:
	uv run python scripts/purpose_drain.py check

_gate-purpose-report:
	-uv run python scripts/purpose_drain.py report

gate-purpose-drain:  ## Classify a running gate stack's purpose backlog on the AI mock, dismiss it, and return to .env's provider
	@if [ -z "$$($(GATE_COMPOSE) ps -q --status running reservations)" ]; then \
		echo "gate-purpose-drain: no running gate stack ($(GATE_PROJECT)) to drain"; exit 1; \
	fi
	COMPOSE_FILE=$(TEST_STACK_COMPOSE_FILE) $(GATE_COMPOSE) up -d --no-deps --wait --wait-timeout 120 ai-mock ai-orchestrator
	$(MAKE) _gate-purpose-drain
	$(MAKE) _gate-purpose-check
	$(MAKE) _gate-ai-mock-off
	$(MAKE) _gate-purpose-report

## --- Docker Compose ---

# The first-run `.env` (issue #1310). scripts/init_env.py copies `.env.example` to
# `.env` when `.env` is absent (mode 0600), then fills each value that is blank or a
# `<...>` placeholder: the five docker-compose.yml interpolates with no default
# (POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB, AUTH_SECRET_KEY,
# INTERNAL_API_TOKEN), SECRETS_KEK in a `.env` it creates, and the superadmin seed's
# placeholders. It never changes a value that is set, writes nothing when nothing
# is missing, and prints the names it set; the only generated secret it prints is a
# superadmin password it generated, once. The script's docstring has the rules. Nothing calls
# this target: no other target depends on it and no recipe or workflow runs it, so
# a `.env` changes only when someone types `make init`
# (tests/unit/test_make_init.py pins that). `python3 -I` because a fresh clone may
# have no synced venv yet; the script is standard library only.
init:  ## Create .env from .env.example and generate its missing secrets (never overwrites a value)
	@python3 -I scripts/init_env.py --env-file .env --example .env.example

# The compose project name docker compose itself uses for this checkout: the
# top-level `name:` of the rendered configuration (from -p, COMPOSE_PROJECT_NAME
# in the environment or `.env`, a `name:` key, or the normalised directory
# name). Prints nothing when compose cannot render the configuration. A shell
# command for recipes, used as $$($(COMPOSE_OWN_PROJECT_CMD)).
COMPOSE_OWN_PROJECT_CMD = docker compose config 2>/dev/null | sed -n 's/^name: //p' | head -n 1

# -- Docker Compose -----------------------------------------------------------

# The gateway's TLS certificate (issue #1239). Traefik loads the two files
# infra/traefik/dynamic.yml names, server-chain.crt and server.key, for SNI
# clients and as the default certificate (the one a client connecting by IP
# address, with no SNI, is served). Neither file is tracked, so this target
# generates them, once: when server.key is ABSENT it writes a new key and a
# ten-year self-signed certificate whose SANs are DNS:localhost, IP:127.0.0.1,
# IP:<HERD_GATEWAY_BIND> when that is set to an address other than 0.0.0.0
# (GATEWAY_BIND above, from the environment or .env), and every entry of
# CERT_SANS (comma-separated DNS:<name> and IP:<address> entries). When the
# key exists it prints one line and runs no openssl, except that a key whose
# certificate is missing gets a new self-signed certificate (the key is never
# rewritten). CERT_FORCE=1 regenerates both and says so. `make up`, `dev`,
# `prod`, and the gate's `_master-stack-up` depend on it, so a fresh clone is
# served this certificate rather than Traefik's built-in default by
# construction, and on a checkout that has its files the dependency changes
# nothing. ci.yml's integration job and nightly.yml start their stacks with
# `make _ci-stack-up`, not `make up`, so each runs `make certs` as a step first. Deliberately $(MAKE)-free, so `make -n certs` stays a dry run.
certs:  ## Generate the gateway's self-signed TLS certificate if it has no key (CERT_SANS, CERT_FORCE=1)
	@HERD_CERT_BIND="$(GATEWAY_BIND)" CERT_SANS="$(CERT_SANS)" CERT_FORCE="$(CERT_FORCE)" sh scripts/make_certs.sh infra/traefik/certs

up: dev  ## Start the full stack in dev mode (hot reload), alias of dev

# `make up` (and `make dev`) ends with one line: the address (GATEWAY_URL_TO_OPEN,
# with its hint for a reader on another machine when it is a loopback address) and the
# account to sign in with. It names the .env settings the superadmin came from and
# never prints or reads a password. Pinned in tests/unit/test_gateway_ports_guard.py.
dev: _assert-gateway-ports-free _assert-init-files-readable certs  ## Start the full stack in dev mode (build + detached)
	docker compose up --build -d
	@echo "HERD is starting at $(GATEWAY_URL_TO_OPEN). Sign in with SUPERADMIN_EMAIL and SUPERADMIN_PASSWORD from .env (the setup step printed both if it wrote them). Editing them after the first start does not change the account."

prod: _assert-gateway-ports-free _assert-init-files-readable certs  ## Start the stack without dev overrides (no reload)
	docker compose -f docker-compose.yml up --build -d

# An isolated extra stack beside the one on the default ports (STACK and
# STACK_PORT_BASE above; docs/specs/DEVELOPMENT.md "A second stack"). stack-up
# builds and starts the test stack's files plus docker-compose.stack.yml (the AI
# mock answers every AI request, as on the gate stack) as compose project STACK on
# its own ports, after the gateway ports guard, and returns once every service is
# healthy (--wait), printing the URL it serves. The project is only ever one that
# has nothing yet or that stack-up started (the ownership check above runs first).
# stack-down removes exactly that project: its containers (the e2e Selenium
# included, hence --profile e2e), its volumes (-v), its networks, and then, through
# scripts/extra_stack.sh rmi, the images built for it: only images that carry both
# the project's label and the marker label (pulled images are kept; compose's own
# `--rmi local` is not used because it removes `<project>-<service>` images
# whatever built them). It then fails unless scripts/extra_stack.sh finds nothing
# of the project left. Both name the project and the files on every compose call.
# The stack reads the checkout's `.env` as every stack does (make a fresh one with
# `make init` for each extra stack); its ports, CORS_ORIGINS, and the harness URLs
# come from STACK_PORT_BASE instead. The other targets in STACK_TARGETS given the
# same STACK and STACK_PORT_BASE address the stack:
# `make test-contract STACK=... STACK_PORT_BASE=...`.
stack-up: _assert-gateway-ports-free _assert-init-files-readable certs  ## Start an isolated extra stack on its own ports (STACK=<project> STACK_PORT_BASE=<10000..50000>)
	$(STACK_COMPOSE) up -d --build --wait --wait-timeout 600
	@echo "=== extra stack $(STACK) is up at $(GATEWAY_URL_TO_OPEN) (remove it with: make stack-down STACK=$(STACK) STACK_PORT_BASE=$(STACK_PORT_BASE)) ==="

stack-down:  ## Remove an extra stack: its containers, volumes, networks, and built images (STACK=<project> STACK_PORT_BASE=<base>)
	$(STACK_COMPOSE) --profile e2e down -v --remove-orphans
	@sh scripts/extra_stack.sh rmi '$(STACK)'
	@sh scripts/extra_stack.sh gone '$(STACK)' && echo "=== extra stack $(STACK) removed: no container, volume, network, or image of it is left ==="

# Refuses `make up`/`dev`/`prod`/`stack-up` while ANOTHER compose project
# (typically the seeded gate stack a successful `make everything` leaves serving
# the gateway URL) already publishes the host port this stack's gateway is about
# to bind for HTTP or HTTPS (GATEWAY_HTTP_PORT and GATEWAY_HTTPS_PORT, 80 and 443
# by default), so stacks on different ports run side by side. Starting anyway
# never worked: the new Traefik cannot bind and stays Created, and the new
# stack's postgres and nats can come up with no network attached, so every
# service dies on a name-resolution error. Our own project is allowed, so
# re-running `make up` on a running dev stack still works. "Our own project" is
# the name docker compose itself reports for this checkout
# (COMPOSE_OWN_PROJECT_CMD), not DEV_PROJECT: compose keeps `_` and drops `.`
# and spaces where DEV_PROJECT turns them into `-`, and compose also honours
# COMPOSE_PROJECT_NAME from `.env`, which make never reads. When compose
# cannot answer (the name comes back empty) the guard fails closed (exit 2).
# HERD_STACK_PORT_BASE is empty except under `stack-up`, where the port settings a
# refusal otherwise names are set from the base, so the refusal names another base.
# START_RETRY is what the refusal says to run once the ports are free (issue #2326): the
# start goal that was given, so `make prod` never sends its reader to `make up`, which
# starts another stack. It is empty under STACK, where the script names that stack's own
# `make stack-up` command from the project and the base.
START_RETRY := $(if $(strip $(STACK)),,run 'make $(or $(filter up dev prod,$(MAKECMDGOALS)),up)')
_assert-gateway-ports-free:
	@own=$$($(COMPOSE_OWN_PROJECT_CMD)); \
		HERD_STACK_PORT_BASE="$(STACK_PORT_BASE)" HERD_GATE_PROJECT="$(GATE_PROJECT)" HERD_GATEWAY_HOST="$(GATEWAY_HOST)" HERD_GATEWAY_URL_HINT="$(GATEWAY_URL_HINT)" HERD_GATEWAY_HTTP_PORT="$(GATEWAY_HTTP_PORT)" HERD_GATEWAY_HTTPS_PORT="$(GATEWAY_HTTPS_PORT)" sh scripts/check_gateway_ports_free.sh "$$own" "$(START_RETRY)"

# Refuses `make up`/`dev`/`prod`/`stack-up` and the gate's `_master-stack-up` when
# an init file compose mounts into the postgres container (POSTGRES_INIT_FILES) is
# not readable by other users (issue #2117). Under a umask that takes read access
# away from other users (077 or 027, for example) a fresh clone's
# infra/postgres/init.sql is mode 600 or 640; the container's postgres user
# cannot read it, the first start fails on it, and the restart skips
# initialization, leaving a database with none of the service schemas.
# scripts/check_init_files_readable.sh names the file and its mode, and the remedy
# for the whole checkout: under such a umask the service images cannot read their own
# code either, so making this one file readable is not enough.
# tests/unit/test_postgres_init_readable.py keeps POSTGRES_INIT_FILES equal to the init
# files docker-compose.yml mounts.
POSTGRES_INIT_FILES := infra/postgres/init.sql
_assert-init-files-readable:
	@sh scripts/check_init_files_readable.sh $(POSTGRES_INIT_FILES)

# Every compose `down` below carries --profile e2e: a profile-gated service that is
# not enabled is neither an active service nor an orphan, so a plain `down` (even
# with --remove-orphans) leaves the e2e Selenium container running. Left behind
# by the dev project it holds host port 4444 and the gate's e2e phase then fails
# at Selenium recreate ("Bind for 127.0.0.1:4444 failed") before any test runs.
down:  ## Stop the stack (including the e2e Selenium container if it is up)
	docker compose --profile e2e down

build:  ## Build all service images
	docker compose build

# `make logs` follows the logs of the stack that is running (issue #1745). On a
# project with no containers `docker compose logs -f` prints nothing and exits 0,
# and after a `make everything` the stack serving the gateway is the gate
# project, not this checkout's own, so:
# - this checkout's own project (the name compose reports, COMPOSE_OWN_PROJECT_CMD)
#   has a container, running or stopped: `docker compose logs -f`, as before. So
#   does a checkout compose cannot name (compose then prints its own error);
# - it has none, and exactly one holder of this stack's gateway ports
#   (GATEWAY_HTTP_PORT or GATEWAY_HTTPS_PORT, 80 and 443 by default) is found and
#   it is a HERD stack, a compose project whose `traefik` service holds the ports
#   (the gate stack, say): one line names that project and why, then
#   `docker compose -p <project> logs -f`;
# - it has none, and no holder, more than one, a compose project that is not a
#   HERD stack, or a container compose did not start holds those ports: it follows
#   nothing, prints each holder found, says whether it is a HERD stack, gives the
#   command that follows it, and fails. The holders come from the guard script's
#   --list mode, so both use one parser; when Docker cannot be asked it fails with
#   the script's message.
# Under STACK it follows the stack's own project or, when that has no container,
# says so and fails: it never looks for another project (a command line that
# names STACK acts on that stack or stops).
# Every line it prints goes to stderr, so stdout carries only the logs it follows.
# SERVICE=<service>, or several separated by spaces, follows only those compose
# services in every case; each is letters, digits, `.`, `_`, and `-`, and none
# starts with `-`, or make stops before the recipe asks Docker anything. So it
# does on SERVICES given on the command line (a typo for SERVICE), which would
# replace this file's list of services.
# The follow is the shell's last command, run with `exec`, so docker's parent is
# make itself, as when make ran the command directly, and Ctrl-C reaches it the
# same way.
LOGS_SERVICE_CHARS := a b c d e f g h i j k l m n o p q r s t u v w x y z \
	A B C D E F G H I J K L M N O P Q R S T U V W X Y Z 0 1 2 3 4 5 6 7 8 9 . _ -
LOGS_SERVICE_ARGS = $(if $(strip $(SERVICE)), $(strip $(SERVICE)))
logs:  ## Follow the logs of the stack that is running (SERVICE=<service> for one)
	$(if $(filter-out file,$(origin SERVICES)),$(error make logs takes SERVICE=<service>; SERVICES (from the $(origin SERVICES)) would replace the Makefile's list of services))
	$(if $(or $(strip $(call strip_chars,$(SERVICE),$(LOGS_SERVICE_CHARS))),$(filter -%,$(SERVICE))),$(error SERVICE takes compose service names: letters and digits and . _ - only and none starting with -; got '$(SERVICE)'))
	@own=$$($(COMPOSE_OWN_PROJECT_CMD)); \
		if [ -z "$$own" ] || [ -n "$$(docker compose ps -aq 2>/dev/null)" ]; then \
			exec docker compose logs -f$(LOGS_SERVICE_ARGS); \
		fi; \
		if [ -n "$(strip $(STACK))" ]; then \
			echo "Compose project $$own has no containers; under STACK make logs follows only that project. Start it with: make stack-up STACK=$(STACK) STACK_PORT_BASE=$(STACK_PORT_BASE)" >&2; \
			exit 1; \
		fi; \
		holders=$$(HERD_GATEWAY_HTTP_PORT="$(GATEWAY_HTTP_PORT)" HERD_GATEWAY_HTTPS_PORT="$(GATEWAY_HTTPS_PORT)" sh scripts/check_gateway_ports_free.sh --list "$$own") || exit $$?; \
		set -- $$holders; \
		if [ "$$#" -eq 3 ] && [ "$$1" = project ] && [ "$$3" = herd ]; then \
			echo "Compose project $$own has no containers; following compose project $$2, the one HERD stack holding gateway port $(GATEWAY_HTTP_PORT) or $(GATEWAY_HTTPS_PORT) ($(GATEWAY_URL)): docker compose -p $$2 logs -f$(LOGS_SERVICE_ARGS)" >&2; \
			exec docker compose -p "$$2" logs -f$(LOGS_SERVICE_ARGS); \
		fi; \
		if [ -z "$$holders" ]; then \
			echo "Compose project $$own has no containers and no other container holds gateway port $(GATEWAY_HTTP_PORT) or $(GATEWAY_HTTPS_PORT) ($(GATEWAY_URL)): no stack to follow. Start this checkout's with 'make up'; 'docker compose ls' lists the projects that are running." >&2; \
			exit 1; \
		fi; \
		{ \
			echo "Compose project $$own has no containers, and the holders of gateway port $(GATEWAY_HTTP_PORT) or $(GATEWAY_HTTPS_PORT) ($(GATEWAY_URL)) are not exactly one HERD stack (a compose project whose traefik service holds the port), so make logs follows none of them. Follow one with:"; \
			printf '%s\n' "$$holders" | while read -r kind name herd; do \
				if [ "$$kind" = container ]; then \
					echo "  container $$name, which compose did not start: docker logs -f $$name"; \
				elif [ "$$herd" = herd ]; then \
					echo "  compose project $$name, a HERD stack: docker compose -p $$name logs -f$(LOGS_SERVICE_ARGS)"; \
				else \
					echo "  compose project $$name, not a HERD stack (no traefik service of it holds the port): docker compose -p $$name logs -f$(LOGS_SERVICE_ARGS)"; \
				fi; \
			done; \
		} >&2; \
		exit 1

# A Traefik container created before PR #1240 bind-mounts
# infra/traefik/traefik.yml, which no longer exists. RESTARTING it makes Docker
# recreate the missing source as a root-owned directory and the start fails
# ("not a directory"), taking the gateway down; RECREATING it from the current
# definition is safe. So this target first recreates Traefik, alone, when the
# running container still carries that mount, then restarts as before. It
# starts nothing that is not already running.
restart:  ## Restart all running services
	@cid=$$(docker compose ps -q traefik 2>/dev/null); \
		if [ -n "$$cid" ] && docker inspect "$$cid" --format '{{range .Mounts}}{{.Destination}} {{end}}' 2>/dev/null | grep -q '/etc/traefik/traefik.yml'; then \
			echo "Traefik predates the removal of infra/traefik/traefik.yml; recreating it before the restart."; \
			docker compose up -d --no-deps --force-recreate traefik; \
		fi
	docker compose restart

## --- Database migrations ---

# -- Database migrations ------------------------------------------------------
#
# Per-service `migrate-<svc>` and the aggregator `migrate` are generated from
# DB_SERVICES. Only `config` is DB-less, so it has no migrate target;
# ai-orchestrator IS DB-backed (it owns the ai_orchestrator schema) and is
# included in DB_SERVICES, so `make migrate-ai-orchestrator` works.
#
# Since issue #1349 every DB service runs the same upgrade itself when it starts,
# before it answers /health (DB_MIGRATE_ON_START, default true), so once the
# services have started these targets find each schema at its head and change
# nothing. They are for a stack started with DB_MIGRATE_ON_START=false. They exec
# into the RUNNING container, so they run that container's image's migrations, and
# they take no startup lock.

migrate:  ## Run alembic upgrade head in every DB service (services already do it at start)
	@for svc in $(DB_SERVICES); do \
		echo ">>> migrate $$svc"; \
		docker compose exec $$svc alembic upgrade head || exit $$?; \
	done

$(addprefix migrate-,$(DB_SERVICES)):
	docker compose exec $(@:migrate-%=%) alembic upgrade head

## --- Testing ---

# -- Testing ------------------------------------------------------------------
#
# herd-common's declared closure (issue #1415): import every module of herd_common
# in an environment holding ONLY what services/common/pyproject.toml declares (the
# nats and crypto extras included) and nothing of any service, nor the root dev
# group. tests/unit/test_herd_common_declared_deps.py reads the declarations as
# text; this runs them. --frozen installs from uv.lock without rewriting it, so it
# cannot drift from the lock. ci.yml's backend-guards job runs the
# same target, and master-quick and everything call it after linting.
check-herd-common-closure:  ## Import every herd_common module with only herd-common's declared dependencies (no service packages)
	uv run --frozen --isolated --no-default-groups --package herd-common --extra nats --extra crypto python -c "import importlib, pkgutil, herd_common; [importlib.import_module(m.name) for m in pkgutil.walk_packages(herd_common.__path__, 'herd_common.')]"

# Per-service `test-<svc>` and the aggregator `test` are generated from SERVICES.

# Repo-root unit tests (tests/unit/) cover repo-root code like the seedtools
# package. They need no stack and are not under services/, so
# the per-service loops never reach them; both `test` and `coverage` depend on
# this target so they cannot be silently skipped locally or in CI.
test-root:  ## Run the repo-root unit tests (tests/unit, no stack needed)
	$(SUITE_BOUND)uv run pytest tests/unit/ -v --durations=25

# The restarter (infra/restarter/, issue #1326) is not a service under services/,
# so the per-service loops never reach its suite either: test depends on this
# target, and coverage and coverage-parallel (whose suites CI runs in shards) on
# coverage-restarter below, as they do on test-root.
test-restarter:  ## Run the restarter's suite (infra/restarter/tests, no stack needed)
	$(SUITE_BOUND)uv run pytest infra/restarter/tests/ -v

# The AI mock (infra/ai-mock/, issue #1408) is test infrastructure outside services/,
# wired the same way as the restarter: test depends on test-ai-mock, and coverage
# and coverage-parallel on coverage-ai-mock.
test-ai-mock:  ## Run the AI mock's suite (infra/ai-mock/tests, no stack needed)
	$(SUITE_BOUND)uv run pytest infra/ai-mock/tests/ -v

# The loop runs as a shell of its own under scripts/run_bounded.py (SUITE_LOOP, see
# SUITE_BOUND below), and each suite through the script too.
test: test-root test-restarter test-ai-mock  ## Run every backend service's unit suite (plus tests/unit, the restarter, and the AI mock)
	@$(SUITE_LOOP) 'for svc in $(SERVICES); do \
		echo ">>> test $$svc"; \
		(cd services/$$svc && $(subst ','\'',$(call suite_bound,test-$$svc))uv run pytest tests/ -v) || exit $$?; \
	done'

# The recursion census (issue #2036; docs/specs/TESTING.md, the rule on the cyclic
# garbage collector near the recursion limit): every backend suite the gate's coverage
# phase runs (each service in SERVICES, tests/unit, the restarter, and the AI mock),
# each in its own directory as `coverage` runs it, under the pytest plugin
# scripts/recursion_census.py, in file order (-p no:randomly), without coverage. A
# suite fails when one of its tests fails or when the census counts a moment within
# its margin of the recursion limit with the collector on. The loop goes on past a
# failed suite, then prints each suite with its result and wall time and fails when
# any suite did. The live-Postgres suites run under it only when HERD_TEST_PG_DSN
# names a database. No gate and no CI job runs this target.
RECURSION_CENSUS_PYTEST = env PYTHONPATH='$(subst ','\'',$(CURDIR))/scripts'"$${PYTHONPATH:+:$$PYTHONPATH}" uv run --frozen pytest -p recursion_census -p no:randomly -q
recursion-census:  ## Run every backend suite under the recursion census (scripts/recursion_census.py); slow, no gate runs it
	@$(SUITE_LOOP) 'failed=; summary=; \
	for suite in $(addprefix services/,$(SERVICES)) tests/unit infra/restarter infra/ai-mock; do \
		case $$suite in tests/unit) dir=.; tests=tests/unit/;; *) dir=$$suite; tests=tests/;; esac; \
		echo ">>> recursion census $$suite"; start=$$(date +%s); \
		if (cd $$dir && $(subst ','\'',$(call suite_bound,recursion-census-$$suite)$(RECURSION_CENSUS_PYTEST)) $$tests); \
		then result=passed; else result="FAILED (exit $$?)"; failed=1; fi; \
		summary="$$summary  $$suite: $$result, $$(( $$(date +%s) - start )) s\n"; \
	done; \
	printf "recursion census covered these suites:\n%b" "$$summary"; \
	[ -z "$$failed" ]'

# The generated per-service pattern must not emit test-integration: that name
# belongs to the cross-service suite below, and make would let the later
# explicit recipe silently shadow the generated one (it did, until 2026-08-10;
# `make test-integration` could never reach the integration service's unit
# suite). The service's own suite gets an unambiguous name instead.
$(addprefix test-,$(filter-out integration,$(SERVICES))):
	cd services/$(@:test-%=%) && $(SUITE_BOUND)uv run pytest tests/ -v

test-integration-service:  ## Run the integration service's unit suite (test-<svc> for the others)
	cd services/integration && $(SUITE_BOUND)uv run pytest tests/ -v

test-frontend:  ## Run the frontend vitest suite
	cd frontend && npm test

# ci.yml's frontend job runs vitest twice: under the runner's UTC clock and
# under America/Los_Angeles, a zone with daylight saving time (issue #1185,
# pinned by tests/unit/test_ci_frontend_tz_wiring.py). This is the second run,
# the same command with TZ set on it; `make everything` runs it beside
# coverage-frontend, which runs under the host's own zone.
test-frontend-tz:  ## Run the frontend vitest suite under TZ=America/Los_Angeles (as ci.yml does)
	cd frontend && TZ=America/Los_Angeles npm test

# The assistant tests marked `ai_model` assert a live model's own tool-call
# choices (issue #1270): a small local model does not make the same choice every
# time, so they run in their own invocation, test-integration-ai, without -x.
# test-integration keeps -x and leaves them out. Since issue #1408 no gate runs
# test-integration-ai: the gate, CI, and nightly stacks answer AI requests from the
# scripted mock (TEST_STACK_COMPOSE_FILE), where the deterministic tests cover the
# product's AI code paths, and a real model's choices are an opt-in measurement,
# run against a stack whose `.env` names a real provider (`make up`, then
# `make test-integration-ai`); on the mock those tests skip. Pinned by
# tests/unit/test_ai_model_marker_wiring.py.
# The stack suites' preflight (issue #2116). The root pyproject.toml sets pytest's
# asyncio_mode and turns every warning into an error, and pytest-asyncio, which
# knows that option, comes only from the services' dev extras that `make install`
# (uv sync --all-extras) installs. `uv run` alone, as in `make seed`, syncs the
# environment without extras, so a stack suite run before `make install` used to
# stop at "Unknown config option: asyncio_mode" and nothing named the missing step.
# Every target in TEST_DEPS_TARGETS depends on this check instead: one `uv run
# python` that looks pytest_asyncio up without importing it. When it is missing the
# check prints one line naming `make install` on stderr and fails, before the
# target starts anything (the e2e run's Selenium container included); when it is
# installed the check prints nothing and the target runs as before. Any other
# failure of `uv run` keeps uv's own message and exit status. test-load,
# test-load-slow-drivers, test-load-device-plans, test-load-assistant-turns,
# test-load-import-rehearsals, and test-load-ui are not in the list: they
# run locust, which the root dev group installs, so they work before `make install`. ci.yml and nightly.yml run
# `uv sync --all-extras` before any of these targets. Pinned by
# tests/unit/test_stack_test_preflight.py.
TEST_DEPS_TARGETS := test-integration test-integration-ai test-contract ai-eval _test-e2e-run test-smoke nos-test-feature
$(TEST_DEPS_TARGETS): _assert-test-deps

_assert-test-deps:
	@uv run python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('pytest_asyncio') else 3)"; rc=$$?; \
		if [ "$$rc" = 3 ]; then echo "Test dependencies are not installed (pytest-asyncio is missing): run make install first." >&2; fi; \
		exit $$rc

test-integration:  ## Run cross-service integration tests, model-dependent AI tests excluded (needs a running stack)
	uv run pytest tests/integration/ -v --timeout=30 -x -m "not ai_model" -p no:randomly

test-integration-ai:  ## Opt-in: run the real-model AI integration tests (marker ai_model), no fail-fast (needs a stack with a real AI provider)
	uv run pytest tests/integration/ -v --timeout=30 -m ai_model -p no:randomly

# Contract: OpenAPI shape-signature snapshots. Each service's /openapi.json is
# fetched from the live stack and compared against tests/contract/snapshots/<svc>.json.
# Requires the stack to be up (master/everything trap blocks handle that).
# Regenerate snapshots intentionally with HERD_UPDATE_OPENAPI_SNAPSHOTS=1.
test-contract:  ## Run OpenAPI contract snapshot tests (needs a running stack)
	uv run pytest tests/contract/ -v -p no:randomly

# Locust's --host is the gateway root (the locustfile's paths start with /api),
# so a trailing `/api` (or `/api/`) on HERD_BASE_URL is dropped: the exported
# default carries one, while a caller may pass the bare root.
LOAD_HOST = $(patsubst %/api,%,$(patsubst %/,%,$(HERD_BASE_URL)))

# Where the load runs leave their stats, kept whether the run passes or fails
# (issue #1305): `make test-load` writes locust's `--csv` files with the prefix
# `load` (load_stats.csv, load_failures.csv, load_exceptions.csv,
# load_stats_history.csv) and the p95 budget verdict, load_p95_budgets.txt; the
# OIDC sign-in load in _gate-oidc-stack-tests writes the same CSV files with the
# prefix `oidc`. Each run overwrites its own files. An absolute path; nightly.yml
# points it into the workspace and uploads the directory on every run. Under STACK
# the default is herd-load-results-<STACK> instead (set above, before this line).
HERD_LOAD_RESULTS_DIR ?= $(or $(TMPDIR),/tmp)/herd-load-results

# test-load judges every row of tests/load/p95_budgets.json against the run's p95
# (`--p95-budgets`, see the locustfile): a row over its budget, or a budgeted row
# with no requests, fails the run like a request error does; one with 1 to 20
# requests is judged on its median from 5 up and otherwise only reported. The run
# shape (20 users, 5 a second, one minute) is the one the budgets were derived from.
test-load:  ## Run headless locust load test, judged against the p95 budgets (needs a running stack)
	cd tests/load && uv run locust -f locustfile.py --host $(LOAD_HOST) --headless -u 20 -r 5 --run-time 1m --csv "$(HERD_LOAD_RESULTS_DIR)/load" --p95-budgets p95_budgets.json; rc=$$?; echo "Load stats and the p95 budget verdict: $(HERD_LOAD_RESULTS_DIR)/load_stats.csv, $(HERD_LOAD_RESULTS_DIR)/load_p95_budgets.txt"; exit $$rc

# More slow driver calls at once than execution's pool has connections, with the run list
# beside them (issue #2386): one user, judged by the locustfile itself, never by the p95
# budgets. No gate runs it. The stop timeout outlasts the calls that are out when it ends.
test-load-slow-drivers:  ## Run the slow-driver load test alone (needs a running stack)
	cd tests/load && HERD_LOAD_SLOW_DRIVERS=1 uv run locust -f locustfile.py SlowDriverCaller --host $(LOAD_HOST) --headless -u 1 -r 1 --run-time 1m --stop-timeout 60 --csv "$(HERD_LOAD_RESULTS_DIR)/slow_drivers"

# More slow AI drafts at once than ai-orchestrator's pool has connections, with a quota read
# beside them, then confirmed plans of 50 devices and of 500 from a table beside device lists,
# and the list of 100 plans of 500 (issues #2592 and #2608): judged by the locustfile itself,
# never by the p95 budgets. No gate runs it. Needs the AI mock.
test-load-device-plans:  ## Run the device plan load test alone (needs a running stack on the AI mock)
	cd tests/load && HERD_LOAD_DEVICE_PLANS=1 uv run locust -f locustfile.py DevicePlanner --host $(LOAD_HOST) --headless -u 1 -r 1 --run-time 11m --stop-timeout 120 --csv "$(HERD_LOAD_RESULTS_DIR)/device_plans"

# More slow assistant turns at once than ai-orchestrator's pool has connections, with a
# quota read beside them (issue #2557): judged by the locustfile itself, never by the p95
# budgets. No gate runs it. Needs the AI mock.
test-load-assistant-turns:  ## Run the assistant turn load test alone (needs a running, seeded stack on the AI mock)
	cd tests/load && HERD_LOAD_ASSISTANT_TURNS=1 uv run locust -f locustfile.py AssistantCrowd --host $(LOAD_HOST) --headless -u 1 -r 1 --run-time 1m --stop-timeout 60 --csv "$(HERD_LOAD_RESULTS_DIR)/assistant_turns"

# One template and 50 devices rehearsed together again and again, beside device lists (issue
# #2610): judged by the locustfile itself, never by the p95 budgets. No gate runs it.
test-load-import-rehearsals:  ## Run the import rehearsal load test alone (needs a running stack)
	cd tests/load && HERD_LOAD_IMPORT_REHEARSALS=1 uv run locust -f locustfile.py ImportRehearser --host $(LOAD_HOST) --headless -u 2 -r 2 --run-time 1m --stop-timeout 60 --csv "$(HERD_LOAD_RESULTS_DIR)/import_rehearsals"

test-load-ui:  ## Run locust with its web UI (needs a running stack)
	cd tests/load && uv run locust -f locustfile.py --host $(LOAD_HOST)

# Opt-in, scored measurement of AI topology-generator proposal wireability
# (see docs/AI_GENERATE.md, "Measuring proposal wireability"): how often a
# generated proposal's device pairs actually have a physical path between
# them once resolved to real devices, versus just naming valid templates.
# Needs a running, seeded stack with an AI provider configured; the suite
# itself skips unless HERD_AI_EVAL=1 is set. This is a measurement, not a
# gate, so it is deliberately NOT wired into master, everything, or CI.
ai-eval:  ## Run the opt-in AI generate wireability measurement (needs a seeded stack + AI provider)
	HERD_AI_EVAL=1 uv run pytest tests/ai_eval/ -v -s -p no:randomly

# The pytest mark expression the e2e run selects with (issue #1307). Empty, the
# default, selects every test: `make test-e2e`, `make master`'s only e2e pass, and
# the seeded pass. The unseeded pass of `make everything` and nightly.yml passes
# E2E_MARK_EXPR=empty_stack on the command line, so it runs only the tests marked
# @pytest.mark.empty_stack (the ones that need an empty stack or take another path
# on one); every other test runs once, in the seeded pass, against a stack that
# has everything the unseeded one has and more. A plain `:=` here, so a variable of
# that name in the environment is not read unless make runs with -e; the command
# line sets it, and so does an exported MAKEFLAGS that carries E2E_MARK_EXPR=...,
# which make reads as command line. So every gate pass names it on its own
# sub-make (`master` passes E2E_MARK_EXPR= empty), since a value on the command
# line outranks one MAKEFLAGS carries, and test-e2e-seeded empties it on its own
# sub-make, so the seeded pass is always the whole suite. A bare `make test-e2e`
# still reads MAKEFLAGS. tests/unit/test_e2e_pass_selection.py pins that every e2e
# test is selected by at least one pass of nightly.yml, everything, and master.
E2E_MARK_EXPR :=

# The Playwright chromium install that test-smoke and the e2e run start with (a no-op
# once the browser is cached). Playwright's Python package runs its CLI on the Node.js
# it bundles (playwright/driver/node), and that binary needs libatomic.so.1. A host
# without it, such as the Ubuntu 24.04 server cloud image (issue #2116), stops the
# command at once with exit 127 from the dynamic loader, before Playwright can install
# anything, so `uv run playwright install --with-deps chromium`, which installs the
# browser's own OS libraries through sudo apt-get, cannot start either, although its
# Ubuntu 24.04 list names libatomic1. On exit 127 the recipe adds one line naming the
# package and the next command; any other exit keeps Playwright's own output, and the
# exit status is Playwright's either way. A host where the browser's OS libraries are
# missing needs the --with-deps command once (ci.yml and nightly.yml run it). Pinned by
# tests/unit/test_stack_test_preflight.py.
PLAYWRIGHT_INSTALL_CHROMIUM = uv run playwright install chromium || { rc=$$?; if [ "$$rc" = 127 ]; then echo "Playwright's bundled Node.js could not start (exit 127, a missing shared library). On a minimal Debian or Ubuntu host install libatomic1 first: sudo apt-get install -y libatomic1, then run uv run playwright install --with-deps chromium (it asks for sudo) for the browser's own libraries." >&2; fi; exit $$rc; }

# Shared body for test-e2e and test-e2e-seeded (issue #629), so the two
# cannot drift apart. HERD_E2E_REQUIRE_NO_SKIP is whatever the caller's
# environment/command line already has: test-e2e leaves it unset, test-e2e-seeded
# sets it to 1 before invoking this via a recursive $(MAKE).
# The Selenium recreate uses --wait, which blocks until the healthcheck in
# docker-compose.override.yml passes. Without it pytest starts within seconds of
# the container start, and the host-side Chromium can observe the new veth's
# address churn mid-load: net::ERR_NETWORK_CHANGED on the app bundle, an empty
# root element, and a 30s login timeout on the first Playwright test.
# --wait-timeout bounds that wait (issue #783): without it a wedged Grid
# healthcheck blocks here indefinitely with no diagnostic; compose fails
# with a clear "container ... did not become healthy" message instead.
_test-e2e-run:
	-docker compose --profile e2e rm -fsv selenium
	docker compose --profile e2e up -d --force-recreate --wait --wait-timeout 120 selenium
	$(PLAYWRIGHT_INSTALL_CHROMIUM)
	@uv run python -c "import os, tempfile; print('e2e failure artifacts (if any) go to: ' + (os.environ.get('HERD_E2E_ARTIFACT_DIR') or os.path.join(tempfile.gettempdir(), 'herd-e2e-artifacts')))"
	uv run pytest tests/e2e/ -v --tb=short -p no:randomly -m "$(E2E_MARK_EXPR)"

test-e2e: _test-e2e-run  ## Run e2e tests, Selenium + Playwright (needs a running stack); E2E_MARK_EXPR=empty_stack runs only the empty-stack tests

test-e2e-seeded:  ## Run e2e tests against a seeded stack; fails if any test skips (issue #629)
	HERD_E2E_REQUIRE_NO_SKIP=1 $(MAKE) _test-e2e-run E2E_MARK_EXPR=

test-e2e-stop:  ## Stop and remove the e2e Selenium container
	-docker compose --profile e2e rm -fsv selenium

# The Playwright smoke pass (issue #1303): every routed page loaded as an admin,
# its landmark rendered, no console error and no failed same-origin request
# during the load, and its last control reachable with the mouse wheel
# (tests/e2e/test_smoke_playwright.py, marker `smoke`). Playwright only, so it
# needs no Selenium container, and ci.yml's integration job runs it on every PR
# after the integration tests. HERD_E2E_REQUIRE_NO_SKIP=1 because the smoke
# tests create what they need and never skip on a working stack, seeded or
# not. The full e2e runs (test-e2e, test-e2e-seeded) collect the same tests.
test-smoke:  ## Run the Playwright smoke pass over every routed page (needs a running stack)
	$(PLAYWRIGHT_INSTALL_CHROMIUM)
	@uv run python -c "import os, tempfile; print('e2e failure artifacts (if any) go to: ' + (os.environ.get('HERD_E2E_ARTIFACT_DIR') or os.path.join(tempfile.gettempdir(), 'herd-e2e-artifacts')))"
	HERD_E2E_REQUIRE_NO_SKIP=1 uv run pytest tests/e2e/ -m smoke -v --tb=short -p no:randomly

# CI stack start (issue #2039), the "Start stack" step of ci.yml's integration job
# and nightly.yml's full-stack job, one path for both. scripts/ci_stack_up.sh
# prints the host's listeners on the gateway's two host ports, runs
# `docker compose up -d`, and when Docker cannot bind one of those ports names
# what listens on it and tries again a bounded number of times; any other compose
# failure exits at once with compose's status. The ports passed are the ones this
# Makefile derives (GATEWAY_HTTP_PORT, GATEWAY_HTTPS_PORT), which both workflows
# set to 10080 and 10443 in their job env. Not for a developer's host: `make up`
# keeps its own guard (_assert-gateway-ports-free).
_ci-stack-up:
	@HERD_GATEWAY_HTTP_PORT="$(GATEWAY_HTTP_PORT)" HERD_GATEWAY_HTTPS_PORT="$(GATEWAY_HTTPS_PORT)" sh scripts/ci_stack_up.sh

# Failure diagnostics collector (issue #648), shared by ci.yml's integration
# job and nightly.yml's full-stack job so the collection logic lives once and
# the two cannot drift apart. DIAG_DIR is where the files land (a caller sets
# it to an absolute or workflow-relative path; default is the cwd). Every
# collector line ends in `|| true`: the default Actions shell is `bash -e`,
# so a wedged daemon failing the first command would otherwise skip every
# collector after it, and each destination is created by its own redirect
# regardless. `docker compose ps -a` (not the bare form) is deliberate: an
# exited/crashed container is the state this step most needs to catch, and
# the bare form omits it. Per-service log files come from the same `-a`
# services listing so a container that already exited still gets its own
# file. This target must not depend on why the caller failed; it only reads
# current Docker/compose state.
DIAG_DIR ?= .
_collect-stack-diagnostics:
	mkdir -p $(DIAG_DIR)
	docker compose ps -a > $(DIAG_DIR)/compose-ps.txt || true
	docker ps -a > $(DIAG_DIR)/docker-ps-a.txt || true
	docker compose logs --no-color --timestamps > $(DIAG_DIR)/compose-logs.txt || true
	for svc in $$(docker compose ps --services -a 2>/dev/null); do \
		docker compose logs --no-color --timestamps "$$svc" > "$(DIAG_DIR)/logs-$$svc.txt" || true; \
	done

## --- Test labs (LDAP, OIDC, NOS) ---

# -- LDAP test server (infra/ldap-test) ---------------------------------------
#
# A checked-in osixia/openldap compose file under infra/ldap-test seeds the
# exact fixtures the live-LDAP auth tests assert (user1..user25, Password1,
# dc=company,dc=local), plus dedicated ldapit-* identities for the
# stack-level integration tests (70-seed-integration.ldif, issue #572). It is
# stateless: down discards the directory, up reseeds it from the bundled
# LDIF. The compose healthcheck, bound as cn=admin, searches for
# cn=herd-it-eng (the last entry of the last LDIF file), so `up --wait`
# returns only once the seed is actually fully queryable, not merely once
# slapd answers.
#
# The master and everything gates run these tests through _gate-ldap-tests,
# which hard-requires the server (HERD_TEST_LDAP_REQUIRED=1 turns the
# unreachable-server skip into a failure) and stops it afterward only if the
# gate started it; a server you started yourself is left running.
#
# _gate-ldap-tests only proves the directory itself answers correctly
# (services/auth/tests/test_ldap_service_live.py, no HERD stack involved). Two
# later, sibling phases close the rest of the gap (issue #572), both run
# after test-e2e in both master and everything:
#
#   _gate-ldap-stack-tests proves the STACK can actually authenticate
#   against the directory: the ephemeral gate stack always boots with
#   AUTH_METHOD=local, so tests/integration/test_ldap_auth.py and the new
#   tests/integration/test_ldap_sync_admin.py were never exercised by any
#   gate before this. It connects ldap-test onto the gate project's network,
#   recreates ONLY the gate's auth service in LDAP mode (--no-deps
#   --force-recreate, so postgres/nats/etc keep running), runs those two
#   integration files, then ALWAYS restores auth to local mode and
#   disconnects the network before any later phase (seeding, load tests)
#   runs, so master/everything still end on a local-auth stack. Its recipe
#   deliberately never calls $(MAKE) (see the target's own comment) so
#   `make -n` stays a genuine dry run.
#
#   _gate-pg-live-tests runs right after it: every
#   services/*/tests/*_live_pg.py suite (the LDAP sync service is one of
#   them; see the target's own comment below), hard-required via
#   HERD_TEST_PG_REQUIRED=1, against the gate stack's own Postgres, most of
#   them against its migrated schemas. It needs no LDAP mode, so it is a
#   separate step rather than nested inside _gate-ldap-stack-tests.

# Pinned with -p (not left to the compose file's own `name: herd-ldap-test`)
# after an incident on 2026-08-26: COMPOSE_PROJECT_NAME is exported into
# _gate-ldap-stack-tests' recipe environment (that is how the gate targets
# pass it along), and a COMPOSE_PROJECT_NAME env var outranks a compose
# file's `name:` attribute in project-name resolution, so every bare
# $(LDAP_COMPOSE) call was silently resolving to the GATE project instead of
# herd-ldap-test. A `down -v --remove-orphans` run that way treats every
# gate-stack container as an orphan of a project whose compose file only
# defines one service, ldap, and removes them all: it turned a routine
# LDAP-test-server teardown into a full gate-stack teardown. -p is the only
# project-name source docker compose never lets an environment variable
# override, so it is pinned explicitly here even though the file also
# carries the same name via `name:` (kept for standalone `docker compose`
# invocations against this file with no -p, e.g. a developer running it by
# hand from infra/ldap-test/).
LDAP_COMPOSE := docker compose -p herd-ldap-test -f infra/ldap-test/docker-compose.yml
HERD_TEST_LDAP_HOST ?= 127.0.0.1
HERD_TEST_LDAP_PORT ?= 389

# What every `up --wait` of a test lab (LDAP_COMPOSE, OIDC_COMPOSE, NOS_COMPOSE)
# runs when it fails, before the recipe exits non-zero: print the lab's own
# container logs. `up --wait` reports only `container ldap-test exited (1)`; the
# reason is in the container's log, and a CI runner is gone by the time anyone
# could read it (the 2026-12-03 nightly). $(1) names the lab, $(2) is its pinned
# compose command. tests/unit/test_makefile_stack_lifecycle.py pins this
# definition and fails on a lab `up` that is not written as
# `up ... --wait ... || { $(call lab_start_failed,<lab>,$(<LAB>_COMPOSE)); exit 1; }`
# (a `$(<LAB>_COMPOSE) down ...;` may sit before the `exit 1`).
lab_start_failed = echo "$(1) did not start; its container log follows:"; $(2) logs --no-color --timestamps

ldap-up:  ## Start the checked-in LDAP test server (infra/ldap-test), wait until seeded
	HERD_TEST_LDAP_PORT=$(HERD_TEST_LDAP_PORT) $(LDAP_COMPOSE) up -d --wait || { $(call lab_start_failed,LDAP test server,$(LDAP_COMPOSE)); exit 1; }
	@echo "LDAP test server up on ldap://$(HERD_TEST_LDAP_HOST):$(HERD_TEST_LDAP_PORT)"

# --remove-orphans is safe here (unlike the calls _gate-ldap-stack-tests used
# to make before 2026-08-26): $(LDAP_COMPOSE) is pinned to project
# herd-ldap-test via -p, exclusively owned by this one compose file, so an
# orphan can only ever be a leftover container from a past version of that
# file's own service list, never another project's containers.
ldap-down:  ## Stop and remove the LDAP test server
	$(LDAP_COMPOSE) down -v --remove-orphans

ldap-status:  ## Show the LDAP test server's container status
	$(LDAP_COMPOSE) ps

ldap-logs:  ## Tail the LDAP test server's logs
	$(LDAP_COMPOSE) logs -f

ldap-reset:  ## Recreate the LDAP test server and reseed it from the checked-in LDIF
	$(LDAP_COMPOSE) down -v --remove-orphans
	$(MAKE) ldap-up

# Run only the live-LDAP auth tests, hard-required: asking for them explicitly
# and getting 10 skips because the server is down would be a silent no-op, so
# this fails loudly instead. `make ldap-up test-auth-ldap` starts the server
# first.
test-auth-ldap:  ## Run the live-LDAP auth tests (no skips; needs ldap-up)
	cd services/auth && HERD_TEST_LDAP_HOST=$(HERD_TEST_LDAP_HOST) HERD_TEST_LDAP_PORT=$(HERD_TEST_LDAP_PORT) \
		HERD_TEST_LDAP_REQUIRED=1 uv run pytest tests/test_ldap_service_live.py -v -p no:randomly

# Gate phase used by master and everything: boot the server if (and only if)
# it is not already running, run the hard-required tests, then tear down only
# what this run started. The trap covers the failure path too, so a red test
# run cannot strand a gate-started container. A SIGINT, SIGTERM, or SIGHUP the trap
# handled fails the target (`sig`, as in the everything stack line); SIGHUP is trapped
# so that a closed terminal still tears down (issue #1999). The traps are set
# before the probe, so a signal during the bring-up tears the server down too.
# Both traps choose with a `case` on `started`, never an `if` on a test (issue
# #2000): under dash a signal handled right after the test returned false handed the
# `if` the status found on entry to the outermost trap, 0 after a passing run, so a
# run that found the server up tore it down. Before it tears down, each trap points a
# hung-up terminal's output at the null device (HUNG_UP_TERMINAL_TO_NULL).
_gate-ldap-tests:
	@started=0; sig=0; \
	trap 'case $$started in 1) $(HUNG_UP_TERMINAL_TO_NULL); $(MAKE) ldap-down;; esac' EXIT; \
	trap 'sig=1; case $$started in 1) $(HUNG_UP_TERMINAL_TO_NULL); $(MAKE) ldap-down;; esac' INT TERM HUP; \
	[ "$$sig" = 0 ] && if ! docker ps --format '{{.Names}}' | grep -q '^ldap-test$$'; then \
		[ "$$sig" = 0 ] && started=1 && $(MAKE) ldap-up; \
	else \
		echo "LDAP test server already running; leaving it up afterward."; \
	fi; \
	[ "$$sig" = 0 ] && $(MAKE) test-auth-ldap && [ "$$sig" = 0 ]

# -- OIDC test provider (infra/oidc-test) -------------------------------------
#
# A checked-in Dex (ghcr.io/dexidp/dex) compose file under infra/oidc-test with
# a static client for HERD and the fixture users the live OIDC auth tests
# assert (ADR 0016 phase 5a, D12). Stateless: down discards every session,
# code, and signing key; up starts again from infra/oidc-test/dex.yaml. The
# compose healthcheck fetches the discovery document from inside the
# container, so `up --wait` returns once Dex can answer a sign-in.
#
# The issuer is http://oidc-test:5556/dex. The port publishes on
# HERD_GATEWAY_BIND (GATEWAY_BIND above, read from the environment or `.env`,
# passed explicitly because compose reads no repo-root `.env` for a file under
# infra/), and the live suite connects to HERD_TEST_OIDC_HOST: the bind address
# when one is set, 127.0.0.1 when it is empty or 0.0.0.0.
#
# The master and everything gates run the suite through _gate-oidc-tests,
# which hard-requires the provider (HERD_TEST_OIDC_REQUIRED=1 turns the
# unreachable-provider skip into a failure) and stops it afterward only if
# the gate started it; a provider you started yourself is left running.
# Pinned with -p for the reason LDAP_COMPOSE is: an exported
# COMPOSE_PROJECT_NAME must never redirect these commands to another project.
OIDC_COMPOSE := docker compose -p herd-oidc-test -f infra/oidc-test/docker-compose.yml
HERD_TEST_OIDC_HOST ?= $(if $(filter-out 0.0.0.0,$(GATEWAY_BIND)),$(GATEWAY_BIND),127.0.0.1)
HERD_TEST_OIDC_PORT ?= 5556

oidc-up:  ## Start the checked-in OIDC test provider (infra/oidc-test, Dex), wait until it answers
	HERD_GATEWAY_BIND=$(GATEWAY_BIND) HERD_TEST_OIDC_PORT=$(HERD_TEST_OIDC_PORT) $(OIDC_COMPOSE) up -d --wait || { $(call lab_start_failed,OIDC test provider,$(OIDC_COMPOSE)); exit 1; }
	@echo "OIDC test provider up: issuer http://oidc-test:5556/dex, published on $(HERD_TEST_OIDC_HOST):$(HERD_TEST_OIDC_PORT)"

# --remove-orphans is safe for the reason it is in ldap-down: the project is
# pinned with -p and owned by this one compose file.
oidc-down:  ## Stop and remove the OIDC test provider
	$(OIDC_COMPOSE) down -v --remove-orphans

oidc-status:  ## Show the OIDC test provider's container status
	$(OIDC_COMPOSE) ps

# Run only the live OIDC auth tests, hard-required the way test-auth-ldap is:
# with the provider down every test fails with the remedy instead of
# skipping. `make oidc-up test-auth-oidc` starts the provider first.
test-auth-oidc:  ## Run the live OIDC auth tests against Dex (no skips; needs oidc-up)
	cd services/auth && HERD_TEST_OIDC_HOST=$(HERD_TEST_OIDC_HOST) HERD_TEST_OIDC_PORT=$(HERD_TEST_OIDC_PORT) \
		HERD_TEST_OIDC_REQUIRED=1 uv run pytest tests/test_oidc_service_live.py -v -p no:randomly

# Gate phase used by master and everything, the _gate-ldap-tests shape: boot
# the provider if (and only if) it is not already running, run the
# hard-required tests, then tear down only what this run started; the trap
# covers the failure path and a signal during the bring-up too, SIGHUP included,
# and both traps choose with a `case` on `started` for the reason given there. It
# reuses any running container named oidc-test as it finds it, so a provider started from
# another checkout or from an older dex.yaml must be stopped first (`make oidc-down`).
_gate-oidc-tests:
	@started=0; sig=0; \
	trap 'case $$started in 1) $(HUNG_UP_TERMINAL_TO_NULL); $(MAKE) oidc-down;; esac' EXIT; \
	trap 'sig=1; case $$started in 1) $(HUNG_UP_TERMINAL_TO_NULL); $(MAKE) oidc-down;; esac' INT TERM HUP; \
	[ "$$sig" = 0 ] && if ! docker ps --format '{{.Names}}' | grep -q '^oidc-test$$'; then \
		[ "$$sig" = 0 ] && started=1 && $(MAKE) oidc-up; \
	else \
		echo "OIDC test provider already running; leaving it up afterward."; \
	fi; \
	[ "$$sig" = 0 ] && $(MAKE) test-auth-oidc && [ "$$sig" = 0 ]

# Checked-in emulated-gear test lab (infra/nos-test, docs/NOS_LAB.md): phase 0
# of the emulated-gear test tier (ADR 0010). License-free, needs no external
# Proxmox host, unlike network-simulator. Not wired into `make test` or `make
# master`; `make everything` runs the dialect tier (nos-test-dialect, below)
# as one of its phases, and the via-stack tier runs only in nightly.yml.
# Pinned with -p (own compose project
# herd-nos-test, own network herd-nos-test-net) for the same reason
# LDAP_COMPOSE is pinned: an exported COMPOSE_PROJECT_NAME must never be able
# to redirect a `down` on this file onto another project's containers.
NOS_COMPOSE := docker compose -p herd-nos-test -f infra/nos-test/docker-compose.yml
HERD_TEST_SRL_HOST ?= 127.0.0.1
HERD_TEST_FRR_HOST ?= 127.0.0.1
HERD_TEST_SRL_PORT ?= 2223
HERD_TEST_FRR_PORT ?= 2224

nos-up:  ## Start the checked-in NOS test lab (infra/nos-test), wait until healthy
	HERD_TEST_SRL_PORT=$(HERD_TEST_SRL_PORT) HERD_TEST_FRR_PORT=$(HERD_TEST_FRR_PORT) \
		$(NOS_COMPOSE) up -d --build --wait || { $(call lab_start_failed,NOS test lab,$(NOS_COMPOSE)); exit 1; }
	@echo "NOS test lab up: SR Linux ssh://$(HERD_TEST_SRL_HOST):$(HERD_TEST_SRL_PORT), FRR ssh://$(HERD_TEST_FRR_HOST):$(HERD_TEST_FRR_PORT)"

nos-down:  ## Stop and remove the NOS test lab
	$(NOS_COMPOSE) down -v

nos-status:  ## Show the NOS test lab's container status
	$(NOS_COMPOSE) ps

nos-logs:  ## Tail the NOS test lab's logs
	$(NOS_COMPOSE) logs -f

nos-reset:  ## Recreate the NOS test lab from scratch (discards all node state)
	$(NOS_COMPOSE) down -v
	$(MAKE) nos-up

# NOS lab failure diagnostics (issue #1837), shared by ci.yml's nos-dialect job
# and nightly.yml's full-stack job so the two cannot drift apart. Writes to
# DIAG_DIR (defined with _collect-stack-diagnostics above): both nodes' container
# logs, the FRR node's process list, the zebra and staticd log files the FRR
# image's daemon options name (infra/nos-test/frr/Dockerfile), and the last 200
# lines of the host's kernel log. A daemon's own log is where the reason it
# exited is; the container log holds only watchfrr's "state -> down" line. The
# daemon logs are read with `docker cp`, which also reaches a stopped
# container, the case where they matter most; the process list needs a running
# node, so a failed `docker exec ... ps` writes a line saying so instead of
# leaving an empty file. The kernel log needs root: `sudo -n` never prompts,
# so on a host without passwordless sudo the file is empty. Every collector
# ends in `|| true` for the same reason _collect-stack-diagnostics' do: a lab
# that is gone must not skip the rest. tests/unit/test_nos_lab_frr_health.py
# pins each collector's line, that every log file the Dockerfile names is
# collected here, and that both workflows upload what this writes.
_collect-nos-lab-diagnostics:
	mkdir -p $(DIAG_DIR)
	$(NOS_COMPOSE) logs --tail 400 > $(DIAG_DIR)/nos-lab-logs.txt 2>&1 || true
	docker exec nos-test-frr ps > $(DIAG_DIR)/nos-frr-ps.txt 2>&1 || echo "docker exec nos-test-frr ps failed: the node was not running, or docker could not reach it" >> $(DIAG_DIR)/nos-frr-ps.txt || true
	docker cp nos-test-frr:/var/log/frr/zebra.log $(DIAG_DIR)/nos-frr-zebra-log.txt || true
	docker cp nos-test-frr:/var/log/frr/staticd.log $(DIAG_DIR)/nos-frr-staticd-log.txt || true
	sudo -n dmesg -T 2>/dev/null | tail -200 > $(DIAG_DIR)/nos-host-kernel.txt || true

# Attach/detach the NOS test lab containers to the DEV stack's Docker network,
# so HERD's own execution service can reach them by CONTAINER NAME over
# Docker DNS (proven live 2026-09-11: netmiko from inside the execution
# container reached both nos-test-srl and nos-test-frr by name once
# attached). Container IPs are not stable across a recreate; container names
# are, which is why devices are seeded with field_data.ip set to the
# container name (see seed_nos_lab in seedtools/nos_lab.py), not an IP.
#
# Mirrors _gate-ldap-stack-tests' connect/disconnect trap: `docker compose
# down` on a network that still holds an attached container prints "Resource
# is still in use" but still exits 0 (verified live), so leaving a lab
# container attached never breaks `make clean`/`make down`. It DOES leave the
# network behind, so nos-detach must always be run to undo nos-attach.
#
# Scoped to the DEV stack only (never the gate stack): an explicit
# COMPOSE_PROJECT_NAME in the environment always wins, else DEV_PROJECT
# (CURDIR-derived; compose's own name differs for a directory name with `_` or
# `.`, or when `.env` sets COMPOSE_PROJECT_NAME, which make never reads) is
# used, the same override _gate-ldap-stack-tests supports, needed because a
# worktree's own CURDIR-derived name does not match the dev stack's project
# when the dev stack was booted from a different checkout directory.
NOS_LAB_CONTAINERS := nos-test-srl nos-test-frr

nos-attach:  ## Attach the NOS test lab containers to the dev stack's network (make up first)
	@net=$${COMPOSE_PROJECT_NAME:-$(DEV_PROJECT)}_herd-net; \
	if ! docker network inspect "$$net" >/dev/null 2>&1; then \
		echo "Dev stack network $$net not found; run 'make up' first (or set COMPOSE_PROJECT_NAME)."; \
		exit 1; \
	fi; \
	for c in $(NOS_LAB_CONTAINERS); do \
		if ! docker ps --format '{{.Names}}' | grep -qx "$$c"; then \
			echo "$$c is not running; run 'make nos-up' first."; \
			exit 1; \
		fi; \
		out=$$(docker network connect "$$net" "$$c" 2>&1); rc=$$?; \
		if [ $$rc -ne 0 ] && ! echo "$$out" | grep -qi already; then \
			echo "$$out"; \
			echo "Failed to attach $$c to $$net"; \
			exit 1; \
		fi; \
		echo "Attached $$c to $$net"; \
	done

nos-detach:  ## Detach the NOS test lab containers from the dev stack's network
	@net=$${COMPOSE_PROJECT_NAME:-$(DEV_PROJECT)}_herd-net; \
	echo "Target network: $$net"; \
	fail=0; \
	for c in $(NOS_LAB_CONTAINERS); do \
		if ! docker inspect "$$c" >/dev/null 2>&1; then \
			echo "$$c: container not found, nothing to detach"; \
			continue; \
		fi; \
		netjson=$$(docker inspect "$$c" --format '{{json .NetworkSettings.Networks}}' 2>/dev/null); \
		case "$$netjson" in \
			*"\"$$net\":"*) attached=yes ;; \
			*) attached=no ;; \
		esac; \
		if [ "$$attached" = no ]; then \
			echo "$$c: not attached to $$net"; \
			continue; \
		fi; \
		out=$$(docker network disconnect "$$net" "$$c" 2>&1); rc=$$?; \
		if [ $$rc -ne 0 ]; then \
			echo "$$out"; \
			echo "$$c: failed to detach from $$net"; \
			fail=1; \
		else \
			echo "$$c: detached from $$net"; \
		fi; \
	done; \
	exit $$fail

# NOS lab test tiers (issue #785, decided 2026-09-12). Every file under
# tests/nos_lab/ belongs to exactly one of the two lists below, and
# tests/unit/test_nos_lab_ci_wiring.py fails if a new file belongs to
# neither, so a new suite cannot quietly go unrun.
#
# - DIALECT suites drive ONE driver against ONE lab node over SSH. No HERD
#   stack is involved, so they are cheap enough to run on every PR
#   (.github/workflows/ci.yml, job nos-dialect).
# - FEATURE suites drive a real device through HERD's own API (reservation,
#   fork save, execution service), so they need a booted and seeded stack
#   with the lab attached to its network. Those run in nightly.yml, after
#   the seed step.
#
# Both workflows call these targets rather than spelling out a pytest
# invocation, so a workflow and a local run cannot drift apart. `make
# everything` also runs nos-test-dialect as its own phase (decided
# 2026-09-12); neither tier runs in `make test` or `make master`, and
# nos-test-feature runs only in nightly.yml (docs/NOS_LAB.md).
NOS_DIALECT_TESTS := \
	tests/nos_lab/test_nos_lab_live.py \
	tests/nos_lab/test_frr_l3_driver_live.py \
	tests/nos_lab/test_frr_mgmt_driver_live.py \
	tests/nos_lab/test_srl_l2_driver_live.py

NOS_FEATURE_TESTS := \
	tests/nos_lab/test_frr_l3_via_stack_live.py \
	tests/nos_lab/test_srl_l2_via_stack_live.py

# Recursion alias. GNU make executes a recipe line that literally contains
# `$(MAKE)` even under `-n`, which for the two targets below would mean a
# `make -n` boots containers and runs a multi-minute live suite for real
# (that is why `make -n _gate-ldap-tests` is not a dry run today). Going
# through an alias hides the literal from that check, so `make -n` prints
# and stops, while a real run recurses exactly as before. The one thing the
# alias gives up is jobserver propagation under `-j`; neither target is ever
# run in parallel.
SUBMAKE := $(MAKE)

# Boot the lab if (and only if) it is not already up, run the dialect
# suites hard-required (HERD_TEST_NOS_REQUIRED=1 turns "lab unreachable"
# into a failure instead of the suites' normal skip, so a CI job asking for
# them can never silently no-op), then tear down only what this run started.
# The trap covers the failure path, so a red run cannot strand a
# target-started lab. Same shape as _gate-ldap-tests above, `sig`, the traps
# armed before the probe, the HUP trap, and the `case` on `started` included (on a
# working host this lab is mostly found up, so a stale-status teardown would take it
# down after a passing run). A signal that stops the probe loop leaves `running`
# at 1 untested, so the lab is said to be running only when no signal came first.
nos-test-dialect:  ## Run the NOS lab dialect suites (boots the lab if it is not already up)
	@started=0; running=1; sig=0; \
	trap 'case $$started in 1) $(HUNG_UP_TERMINAL_TO_NULL); $(SUBMAKE) nos-down;; esac' EXIT; \
	trap 'sig=1; case $$started in 1) $(HUNG_UP_TERMINAL_TO_NULL); $(SUBMAKE) nos-down;; esac' INT TERM HUP; \
	for c in $(NOS_LAB_CONTAINERS); do \
		[ "$$sig" = 0 ] || break; \
		docker ps --format '{{.Names}}' | grep -qx "$$c" || running=0; \
	done; \
	if [ "$$sig" = 0 ] && [ "$$running" = 1 ]; then \
		echo "NOS test lab already running; leaving it up afterward."; \
	else \
		[ "$$sig" = 0 ] && started=1 && $(SUBMAKE) nos-up; \
	fi; \
	[ "$$sig" = 0 ] && HERD_TEST_NOS_REQUIRED=1 uv run pytest $(NOS_DIALECT_TESTS) -v -p no:randomly && [ "$$sig" = 0 ]

# The via-stack half. Unlike nos-test-dialect this one does NOT boot
# anything by itself beyond the attachment: it needs a running HERD stack
# (`make up`, or nightly's `docker compose up -d`) and a running lab
# (`make nos-up`), and fails fast with nos-attach's own wording when the
# stack network is missing, rather than seeding into nothing. The detach
# trap is armed BEFORE the attach so a failure anywhere, including inside
# nos-attach's own loop, still leaves the lab off the stack's network. A SIGINT,
# SIGTERM, or SIGHUP the trap handled starts no later step and fails the target
# (`sig`), so the seeding and the suites never run against a lab the trap has detached.
# COMPOSE_PROJECT_NAME selects which stack: it flows through to
# nos-attach/nos-detach, which is why nightly's full-stack job sets
# COMPOSE_PROJECT_NAME=herd in its environment (issue #1313).
#
# Credentials: the two suites authenticate against the stack as its
# superadmin and read SEED_EMAIL/SEED_PASSWORD, else
# SUPERADMIN_EMAIL/SUPERADMIN_PASSWORD, from the ENVIRONMENT (not from
# .env, which only the stack itself reads), so export them before calling
# this target. Both suites probe the credentials up front and say so
# instead of failing inside a test.
#
# Deliberately NOT wired into master or everything (nightly only, via
# nightly.yml): it needs a running HERD stack plus the lab, and the two
# needs together are a heavier local ask than the dialect tier above carries.
nos-test-feature:  ## Run the NOS lab via-stack feature suites (needs a running stack and lab)
	@net=$${COMPOSE_PROJECT_NAME:-$(DEV_PROJECT)}_herd-net; \
	if ! docker network inspect "$$net" >/dev/null 2>&1; then \
		echo "Dev stack network $$net not found; run 'make up' first (or set COMPOSE_PROJECT_NAME)."; \
		exit 1; \
	fi; \
	sig=0; trap '$(HUNG_UP_TERMINAL_TO_NULL); $(SUBMAKE) nos-detach' EXIT; \
	trap 'sig=1; $(HUNG_UP_TERMINAL_TO_NULL); $(SUBMAKE) nos-detach' INT TERM HUP; \
	[ "$$sig" = 0 ] && $(SUBMAKE) nos-attach && \
	[ "$$sig" = 0 ] && $(SUBMAKE) seed-nos && \
	[ "$$sig" = 0 ] && HERD_TEST_NOS_REQUIRED=1 uv run pytest $(NOS_FEATURE_TESTS) -v -p no:randomly && \
	[ "$$sig" = 0 ]

# Postgres-live suites: every services/*/tests/*_live_pg.py (in auth, common, cabling,
# execution, reservations, inventory, secrets, integration, notifications,
# user-profile, and ai-orchestrator), each run from its own service directory. They prove what the
# SQLite engine every unit suite uses cannot: advisory locks, row locks and SKIP
# LOCKED, native enum and uuid columns, collation, VARCHAR width. It began (issue #572) as the ADR 0011
# sync surface, where the advisory-lock SQL and _SyncSlot's cross-replica
# branch never run on SQLite; those first suites create no application schema
# and work against any reachable Postgres, while most of the later ones need
# the gate's migrated schemas (the cabling and execution suites named below
# are examples). This target needs only a DSN: it is built from .env's
# POSTGRES_USER/PASSWORD/DB plus the gate
# stack's published Postgres host port (POSTGRES_HOST_PORT: POSTGRES_PORT from the
# environment or `.env` as compose reads it, default 5433, the same default
# docker-compose.yml's postgres service publishes on), NOT a
# COMPOSE_PROJECT_NAME lookup, since the host port is fixed regardless of
# compose project and gate-clean already guarantees the dev stack is stopped
# (so port 5433 unambiguously belongs to the gate's postgres) before either
# gate boots. HERD_TEST_PG_REQUIRED=1 turns "Postgres unreachable" into a
# hard failure instead of the tests' normal skip, matching _gate-ldap-tests'
# HERD_TEST_LDAP_REQUIRED=1 discipline. The cabling suites added for issue #626
# (the fork row lock) and issue #721 (the fork port-claim lock) are the
# exception to "any reachable Postgres works": they exercise the real
# cabling.reservation_fork/fork_versions/fork_connections/connections tables, so
# they need the gate's ALREADY-MIGRATED schema, not a throwaway server; each
# creates a few throwaway rows per test (random ids) and deletes them in a
# finally, so they leave the gate's seeded data untouched. The execution suite
# added for issue #817 (the wiring retry drive claim) is in that same category:
# it runs both retry channels as real concurrent tasks against the gate's
# execution ledger tables, proving one row reaches the driver exactly once.
# Since issue #1473 its rows carry 1,000,000 attempts so the stack's own retry
# tick (default cap 10) never selects them, and its own tick runs at a raised
# cap: each of that tick's short due selects takes FOR UPDATE SKIP LOCKED on up
# to 10,000 FAILED ledger rows, foreign ones included, for that select only.
# The execution suite added for issue #1190 (the retry tick's selection
# predicate) needs the migrated execution schema too. It never runs a tick: it
# calls the three due queries on rows it inserts inside a rolled-back
# transaction. Only its three lock tests commit, two rows each (a ledger row
# hidden from the stack's own retry tick by an attempts value above any cap,
# and its reservation_wiring_state row), deleted in a finally.
# The execution suite added for issue #1357 (the VLAN allocation release
# compare-and-swap) needs the migrated execution schema as well. It commits its
# own allocations, memberships, and delete_vlan execution runs under random
# reservation ids plus seeded foreign rows, asserts every vlan_assignments and
# l2_port_assignments row it does not own unchanged and no execution_runs row
# written for its foreign reservation, and deletes its own and its seeded rows
# in a finally.
# The execution suite added for issue #1413 (the join and define side of that
# release) works the same way on the migrated execution schema: random
# reservation ids, seeded foreign rows asserted unchanged, its own rows deleted
# in a finally. Each FAILED row it leaves has at least 1,000,000 attempts, so the
# stack's own retry tick does not select it at any cap below that (the default is
# 10); it runs no tick itself. The test stops one party inside its transaction
# with a gate, holding its row lock, and the other party waits on that lock for
# well under a second before the gate lets the first go.
# The execution suite added for issue #1976 (a redelivered dynamic-instance
# create keeps the ledger row's hypervisor) needs the migrated execution schema
# too. It commits its own dynamic_instances rows under random request,
# reservation, template, and hypervisor ids plus seeded foreign rows of other
# reservations, asserts every dynamic_instances row it does not own unchanged and
# no execution_runs row written for a foreign reservation, and deletes its own and
# its seeded rows, and its own execution_runs rows, in a finally.
# The auth suite added for ADR 0016 phase 2 (the OIDC flow store and JIT
# provisioning races) needs the migrated auth schema with migration 0010's two
# tables. It commits its own users, identities, and flows under random tags,
# seeds foreign rows of each kind, asserts every foreign row unchanged, and
# deletes all of them in a finally; it holds a users-table lock that blocks
# writes (never reads) for well under a second per race, and row locks on
# its own flow rows only.
# The auth suite added for issue #1399 (the superadmin issuer rewrite and
# identity relink) needs the same tables. It commits its own accounts and
# identities under random tags, seeds foreign accounts whose identities share
# its subjects under other issuers, asserts every foreign users and
# federated_identities row unchanged, and deletes all of them in a finally; it
# holds a federated_identities table lock that blocks writes (never reads), or
# one of its own account rows FOR UPDATE, for well under a second per race.
# The reservations suite added for issue #1522 (the pending fork-prune marker's
# SQL NULL, the reconciler's heal, and migration 0018's rewrite) needs the
# migrated reservations schema. Four of its tests commit nothing: each inserts
# its rows, runs the production clear, the heal, the reconciler, or the migration's
# upgrade inside one REPEATABLE READ transaction, and rolls it back; the upgrade
# row-locks any foreign row holding an empty marker until then. The other two (the
# heal's row lock and the attempt stamp's wait) commit one reservation each, in a
# scratch schema.
# The reservations suite added for issue #1543 (migration 0019's reset of
# stored purpose suggestions that are not usable) needs the migrated
# reservations schema. It commits nothing: it inserts its rows, runs the
# upgrade inside one REPEATABLE READ transaction, and rolls it back; the
# upgrade row-locks any foreign row holding an unusable suggestion until then.
# The reservations suite added for issue #1944 (the activity ledger) needs the
# migrated reservations schema at 0024. Its migration test commits nothing: it
# drops and re-creates the two ledger tables inside one transaction and rolls it
# back, holding their ACCESS EXCLUSIVE locks until then (lock_timeout 5 s). Its
# other tests commit reservations of their own under a random user id, with their
# ledger rows, compare every foreign ledger row before and after, and delete their
# reservations (and with them their ledger rows) in a finally (the write-path plan
# check seeds 3,000 reservations and 30,000 ledger rows of its own and runs ANALYZE
# on the three tables); the cost test sends 24,000 events through the consumer's
# write (two probe runs of 1,000, then 1,000 and 10,000 twice each; a bound it
# exceeds is measured once more), about 70 seconds on one development host against
# a Postgres 16 with fsync on, the default (35 with fsync off).
# The inventory suite for the request bounds and the bulk importers' row reasons
# (INV-COL-1 to INV-COL-3, INV-BULK-28) needs the migrated inventory schema. It
# calls the real routes with the request session on that database, commits its
# own driver, templates, devices, ports, device group, and hypervisor under a
# random tag plus a seeded foreign template and device (no poll interval, so no
# health poll picks them up), creates and drops a trigger that fires only for its
# own rows, asserts every row of those tables it does not own unchanged, and
# deletes its own and its seeded rows in a finally each.
# The inventory suite for the device status batch (issue #1351, INV-STATUS-10 and
# INV-STATUS-11) needs the migrated inventory schema. It calls the real route with
# the request session on that database, commits its own template and devices under a
# random tag plus a seeded foreign template and two devices, creates and drops
# triggers that fire on every UPDATE of inventory.devices and raise only for its own
# rows, holds row locks of its own devices from a second session while a batch
# waits, asserts every device it does not own unchanged, and deletes its own and its
# seeded rows in a finally each.
# The secrets suite added for issue #1703 (the internal read by name for a name
# no create could store) needs the migrated secrets schema and writes nothing: it
# sends only lookups by name, each carrying a random tag, and one select that
# PostgreSQL refuses.
# The execution suite added for issue #2134 (the removal of a deleted device's health
# row) writes nothing to the gate's execution schema: each test creates a scratch schema
# of its own, builds the tables there from the models, and drops it after. So does the
# execution suite for the one apply of each live reservation's wiring after an upgrade
# (WIRE-LEDGER-22, WIRE-LAG-5), and the one for an exception from one reservation's L2
# retry apply (WIRE-RETRY-26).
# The common suite added for issue #1348 (migration chain versus model parity)
# writes nothing to the gate's database: for each service with an Alembic chain
# it creates two databases of its own on the same server
# (herd_parity_<service>_<random>_chain and ..._fresh), runs init.sql, the chain,
# and create_all_and_stamp in them, and drops both WITH (FORCE) after, so it needs
# the CREATEDB privilege the compose Postgres user has.
# The common suite added for issue #1349 (the schema upgrade at service start) also
# writes nothing to the gate's database: each test creates a database of its own
# (herd_upgrade_<random>), runs init.sql and a real or a test chain there, and drops
# it WITH (FORCE) after, so it needs CREATEDB too.
# The other reservations suites but the activity ledger's, three inventory suites (the
# config apply races, the reference overlaps, and the bulk round trip), and execution's
# driver text suite commit only in scratch schemas they drop after (issue #2245,
# herd_common.pg_live_suite.scratch_schema), so the stack's own sweep, relays, and
# schedulers select none of their rows. tests/unit/test_pg_live_service_schemas.py
# lists every suite that works in a service's schema, and why.
# tests/unit/test_pg_live_gate_wiring.py fails if a new *_live_pg.py file is
# written and then wired into nothing.
_gate-pg-live-tests:
	@pguser=$$(grep -E '^POSTGRES_USER=' .env 2>/dev/null | head -1 | cut -d= -f2-); \
	pgpass=$$(grep -E '^POSTGRES_PASSWORD=' .env 2>/dev/null | head -1 | cut -d= -f2-); \
	pgdb=$$(grep -E '^POSTGRES_DB=' .env 2>/dev/null | head -1 | cut -d= -f2-); \
	pgport=$(POSTGRES_HOST_PORT); \
	dsn="postgresql+asyncpg://$${pguser:-herd}:$${pgpass:-herd}@127.0.0.1:$${pgport}/$${pgdb:-herd}"; \
	echo "Postgres-live suites against 127.0.0.1:$${pgport}/$${pgdb:-herd}"; \
	(cd services/auth && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_ldap_sync_service_live_pg.py -v -p no:randomly) && \
	(cd services/auth && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_oidc_flow_service_live_pg.py -v -p no:randomly) && \
	(cd services/auth && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_federated_identity_live_pg.py -v -p no:randomly) && \
	(cd services/common && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_advisory_lock_live_pg.py -v -p no:randomly) && \
	(cd services/common && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_rehearsal_turns_live_pg.py -v -p no:randomly) && \
	(cd services/common && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_outbox_wake_live_pg.py -v -p no:randomly) && \
	(cd services/common && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_scratch_schema_live_pg.py -v -p no:randomly) && \
	(cd services/common && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_migration_model_parity_live_pg.py -v -p no:randomly) && \
	(cd services/common && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_schema_upgrade_on_start_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_fork_restore_save_race_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_fork_port_claim_race_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_fork_write_order_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_fork_lines_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_fork_device_set_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_fork_instances_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_l3_route_key_width_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_topology_list_order_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_connection_list_order_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_fork_author_bound_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_topology_save_precondition_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_backbone_races_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_rehearsals_take_turns_live_pg.py -v -p no:randomly) && \
	(cd services/cabling && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_bulk_round_trip_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_wiring_retry_claim_race_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_wiring_record_under_state_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_wiring_retry_due_predicate_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_wiring_lag_sweep_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_vlan_release_cas_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_vlan_join_release_race_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_reservation_wide_allocation_check_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_driver_text_nul_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_request_column_bounds_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_configure_lease_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_driver_call_connection_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_ledger_port_width_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_driver_cache_unchecked_entries_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_run_initiator_migration_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_recipe_runs_follow_the_field_types_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_dynamic_instance_hypervisor_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_dynamic_instance_live_rows_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_route_pin_key_order_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_wiring_ledger_key_writes_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_route_pin_one_live_per_key_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_ledger_one_live_row_per_key_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_wiring_applied_once_after_upgrade_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_l2_owed_removal_keeps_its_row_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_allocation_held_while_removal_owed_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_owed_removal_survives_a_moved_join_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_refused_join_leaves_the_batch_going_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_raised_apply_leaves_the_batch_going_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_l2_steps_act_on_every_row_of_a_port_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_a_join_is_recorded_before_it_is_driven_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_one_pass_drives_a_port_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_every_change_is_recorded_before_it_is_driven_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_a_route_drive_renews_its_claim_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_a_retry_asks_whether_its_join_is_reached_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_a_joined_port_keeps_its_number_counted_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_a_released_number_waits_for_its_delete_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_an_owed_vlan_is_created_without_a_save_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_a_row_written_since_a_retry_read_it_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_joins_of_the_run_history_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_admin_settles_a_wiring_row_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_an_ended_reservation_owes_nothing_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_health_row_removal_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_health_first_poll_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_health_shortened_interval_live_pg.py -v -p no:randomly) && \
	(cd services/execution && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_health_row_columns_migration_live_pg.py -v -p no:randomly) && \
	(cd services/notifications && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_notification_title_width_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_reservation_status_cas_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_reservation_patch_race_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_reservation_patch_end_time_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_availability_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_reservation_booking_race_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_one_connection_at_a_time_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_reservation_sort_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_reservation_list_filters_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_sweep_claim_cancel_race_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_pending_fork_prune_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_prune_spares_booked_devices_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_owed_release_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_fork_device_set_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_booked_revision_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_purpose_suggestion_reset_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_purpose_classify_sweep_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_reservation_ended_at_migration_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_activity_ledger_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_wiring_refusal_race_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_kept_device_names_live_pg.py -v -p no:randomly) && \
	(cd services/reservations && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_report_row_order_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_config_apply_races_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_apply_job_put_back_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_bulk_import_reasons_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_bulk_rehearsal_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_bulk_template_read_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_rehearsals_take_turns_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_bulk_round_trip_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_device_status_batch_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_device_stored_with_its_group_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_driver_bounds_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_driver_archive_races_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_dynamic_template_instance_lock_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_live_ledger_hold_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_reference_overlap_races_live_pg.py -v -p no:randomly) && \
	(cd services/inventory && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_unnamed_template_fields_live_pg.py -v -p no:randomly) && \
	(cd services/secrets && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_secret_names_live_pg.py -v -p no:randomly) && \
	(cd services/secrets && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_request_text_nul_live_pg.py -v -p no:randomly) && \
	(cd services/integration && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_request_text_nul_live_pg.py -v -p no:randomly) && \
	(cd services/user-profile && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_request_text_nul_live_pg.py -v -p no:randomly) && \
	(cd services/user-profile && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_preferences_concurrent_live_pg.py -v -p no:randomly) && \
	(cd services/ai-orchestrator && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_assistant_turns_of_one_conversation_live_pg.py -v -p no:randomly) && \
	(cd services/ai-orchestrator && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_assistant_turn_hold_live_pg.py -v -p no:randomly) && \
	(cd services/ai-orchestrator && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_device_plans_live_pg.py -v -p no:randomly) && \
	(cd services/ai-orchestrator && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_device_plan_proposal_live_pg.py -v -p no:randomly) && \
	(cd services/ai-orchestrator && HERD_TEST_PG_REQUIRED=1 HERD_TEST_PG_DSN="$$dsn" \
		uv run pytest tests/test_device_plan_groups_live_pg.py -v -p no:randomly)

# Gate phase used by master and everything, run after test-e2e (issue #572):
# proves the STACK, not just the directory, can authenticate against LDAP.
# Ensures infra/ldap-test is running (started-here-so-torn-down-here, same
# pattern as _gate-ldap-tests, and self-sufficient: this phase never assumes
# _gate-ldap-tests left the server up), connects it onto the gate compose
# project's network so the gate's auth container can resolve it by name, then
# recreates ONLY the auth service (--no-deps, so postgres/nats/other services
# keep running undisturbed) with AUTH_METHOD=ldap and the matching LDAP_*
# settings for infra/ldap-test's fixtures (see infra/ldap-test/ldif). Shell
# env beats the .env file in compose interpolation, so this override is
# scoped to this one `docker compose up` call and never touches the repo's
# .env. The restore step (trap, so a failing test still runs it; run for a
# SIGINT, SIGTERM, or SIGHUP after a step that passed, it exits 1, not 0) recreates
# auth back to its default (local) env, waits for it to report healthy again,
# disconnects the network, and tears down ldap-test only if this phase
# started it, so master/everything end on a local-auth stack exactly as
# before this phase existed.
# Deliberately calls neither `$(MAKE) ldap-up` nor `$(MAKE) ldap-down` (unlike
# _gate-ldap-tests above): a recipe line containing a literal $(MAKE) reference
# is executed even under `make -n` (GNU Make's documented escape hatch for
# accurate recursive dry-run reporting: the sub-make inherits -n and only
# prints, but every other command on that shell line runs for real), and this
# recipe mixes in real docker network/compose mutation. It inlines the same
# $(LDAP_COMPOSE) commands ldap-up/ldap-down wrap instead, which keeps `make -n
# _gate-ldap-stack-tests` a genuine dry run that prints without touching any
# container; `make -n _gate-pg-live-tests` is one for the same reason. The
# gates are NOT dry-run safe: the master and everything recipes hold `$(MAKE)`
# lines of their own (the line that starts and stops the gate stack among
# them), so never `make -n master` or `make -n everything`.
#
# Also deliberately uses BARE `docker compose` throughout (never
# $(GATE_COMPOSE)'s explicit -p), so this target works against whichever
# compose project COMPOSE_PROJECT_NAME names, not only the master/everything
# gate project: master/everything pass COMPOSE_PROJECT_NAME=$(GATE_PROJECT)
# (see the "make exports command-line variables to recipe environments" note
# near GATE_PROJECT's definition), while nightly.yml's full-stack job sets
# COMPOSE_PROJECT_NAME=herd in its environment for every step, its plain
# `docker compose up -d` included, so this target resolves the same project as
# the stack (falls back to $(GATE_PROJECT) only when COMPOSE_PROJECT_NAME is
# entirely unset, e.g. a standalone local run).
_gate-ldap-stack-tests:
	@net=$${COMPOSE_PROJECT_NAME:-$(GATE_PROJECT)}_herd-net; \
	auth_cid=$$(docker compose ps -q auth 2>/dev/null); \
	if [ -z "$$auth_cid" ]; then \
		echo "No running auth container for project $${COMPOSE_PROJECT_NAME:-$(GATE_PROJECT)} (docker compose ps -q auth returned nothing)."; \
		echo "This target recreates an ALREADY-RUNNING gate stack's auth service; it does not start one."; \
		echo "Bring the target stack up first (e.g. make _master-stack-up / make up), or check COMPOSE_PROJECT_NAME."; \
		exit 1; \
	fi; \
	config_cid=$$(docker compose ps -q config 2>/dev/null); \
	if [ -n "$$config_cid" ] && \
		docker compose exec -T config test -f /data/herd-config/config.json 2>/dev/null && \
		! docker compose exec -T config test -f /data/herd-config/config.bootstrapped 2>/dev/null; then \
		echo "This stack's config.json was saved through the config UI (no config.bootstrapped marker)."; \
		echo "Per herd_common.config_loader precedence it now outranks environment variables, so this target's AUTH_METHOD=ldap / LDAP_* overrides would be silently ignored."; \
		echo "Restore config.bootstrapped, or clear the relevant keys via the config UI, then retry."; \
		exit 1; \
	fi; \
	ldap_started=0; \
	if ! docker ps --format '{{.Names}}' | grep -q '^ldap-test$$'; then \
		echo "Starting infra/ldap-test (LDAP test server)..."; \
		HERD_TEST_LDAP_PORT=$(HERD_TEST_LDAP_PORT) $(LDAP_COMPOSE) up -d --wait || { $(call lab_start_failed,LDAP test server,$(LDAP_COMPOSE)); $(LDAP_COMPOSE) down -v; exit 1; }; \
		ldap_started=1; \
	else \
		echo "LDAP test server already running; leaving it up afterward."; \
	fi; \
	connect_out=$$(docker network connect "$$net" ldap-test 2>&1); \
	rc=$$?; \
	if [ $$rc -ne 0 ] && ! echo "$$connect_out" | grep -qi "already"; then \
		echo "$$connect_out"; \
		echo "Failed to connect ldap-test to $$net"; \
		if [ "$$ldap_started" = 1 ]; then $(LDAP_COMPOSE) down -v; fi; \
		exit 1; \
	fi; \
	wait_auth_healthy() { \
		to=$$1; s=$$(date +%s); \
		cid=$$(docker compose ps -q auth); \
		until [ "$$(docker inspect -f '{{.State.Health.Status}}' "$$cid" 2>/dev/null)" = "healthy" ]; do \
			n=$$(date +%s); \
			if [ $$((n - s)) -gt $$to ]; then \
				echo "Timed out after $${to}s waiting for gate auth to report healthy"; \
				return 1; \
			fi; \
			sleep 2; \
		done; \
		echo "Gate auth healthy after $$(( $$(date +%s) - s ))s"; \
	}; \
	restore() { \
		rc=$$?; \
		$(HUNG_UP_TERMINAL_TO_NULL); \
		if [ "$$rc" = 0 ] && [ "$$#" != 0 ]; then rc=1; fi; \
		echo ""; \
		echo "=== Restoring gate auth to local mode ==="; \
		docker compose up -d --no-deps --force-recreate auth; \
		wait_auth_healthy 90 || true; \
		docker network disconnect "$$net" ldap-test 2>/dev/null || true; \
		if [ "$$ldap_started" = 1 ]; then $(LDAP_COMPOSE) down -v; fi; \
		exit $$rc; \
	}; \
	trap restore EXIT; trap 'restore signal' INT TERM HUP; \
	echo "" && echo "=== Recreating gate auth in LDAP mode ===" && \
	AUTH_METHOD=ldap \
		LDAP_SERVER_URL=ldap://ldap-test:389 \
		LDAP_BIND_DN=cn=admin,dc=company,dc=local \
		LDAP_BIND_PASSWORD=admin \
		LDAP_USER_BASE_DN=ou=people,dc=company,dc=local \
		LDAP_USER_FILTER='(uid={username})' \
		LDAP_USERNAME_ATTRIBUTE=uid \
		LDAP_EMAIL_ATTRIBUTE=mail \
		LDAP_USE_TLS=false \
		LDAP_GROUP_MEMBER_ATTRIBUTE=member \
		LDAP_GROUP_NAME_ATTRIBUTE=cn \
		docker compose up -d --no-deps --force-recreate auth && \
	wait_auth_healthy 90 && \
	echo "" && echo "=== LDAP integration tests against the gate stack ===" && \
	HERD_INTEGRATION_LDAP=1 \
		HERD_TEST_LDAP_HOST=$(HERD_TEST_LDAP_HOST) \
		HERD_TEST_LDAP_PORT=$(HERD_TEST_LDAP_PORT) \
		uv run pytest tests/integration/test_ldap_auth.py tests/integration/test_ldap_sync_admin.py \
			-v --timeout=60 -p no:randomly

# Gate phase used by master and everything right after _gate-ldap-stack-tests,
# and by nightly.yml (ADR 0016 phase 5b, D12): proves the STACK signs users in
# through an OpenID Connect provider. The _gate-ldap-stack-tests shape, step
# for step: refuse when the stack's config.json was saved through the config
# UI (it would outrank the AUTH_METHOD and OIDC_* overrides below); start
# infra/oidc-test only if no container named oidc-test runs (and stop it
# afterward only then); connect it to the stack's network with the alias
# oidc-test, so the gate's auth container reaches the issuer
# http://oidc-test:5556/dex by the same name the host-side browser maps with
# --host-resolver-rules; recreate ONLY auth with AUTH_METHOD=oidc and the lab's
# settings; run the suites; and restore local mode in a trap that also runs on
# failure (recreate auth with its default env, wait for healthy, disconnect,
# stop the lab if this phase started it).
#
# The lab settings: the issuer above over plain HTTP (OIDC_REQUIRE_HTTPS=false,
# the LDAP_USE_TLS=false precedent), the lab's static client `herd` and its
# test-only secret (infra/oidc-test/dex.yaml), the provider name `Dex` (the
# button reads "Sign in with Dex"), break-glass OFF (so the seeded superadmin's
# password login must be refused), and OIDC_REDIRECT_URI derived from
# GATEWAY_URL, the address the stack is browsed at (`make gateway-url`): the
# lab's dex.yaml template registers exactly that callback, from the same
# HERD_GATEWAY_BIND, beside https://localhost's. A lab started earlier from
# another bind address would not have this callback registered; Dex then
# answers its sign-in page with `Unregistered redirect_uri` and the suites
# fail saying so (`make oidc-down` first).
#
# Suites, in order: tests/integration/test_oidc_auth.py (HERD_INTEGRATION_OIDC=1
# hard-requires it), the locust class OidcLoginUser unless OIDC_STACK_LOAD is 0,
# the default (the truth rule of EVERYTHING_LOAD, which everything passes, so
# everything-noload skips this load run too; master runs no load phase), and the
# Playwright test tests/e2e/test_oidc_login_playwright.py (HERD_E2E_OIDC=1
# hard-requires it). Without those variables the same files skip, so the
# ordinary test-integration, test-e2e, and test-load runs against a local-mode
# stack never select them.
#
# Like _gate-ldap-stack-tests it inlines $(OIDC_COMPOSE) instead of calling
# $(MAKE) oidc-up / oidc-down, so its recipe holds no $(MAKE) line and a dry
# run only prints. Bare `docker compose` throughout, for the
# COMPOSE_PROJECT_NAME reason given above _gate-ldap-stack-tests.
OIDC_STACK_LOAD ?= 0
OIDC_STACK_REDIRECT_URI := $(GATEWAY_URL)/api/auth/oidc/callback

_gate-oidc-stack-tests:
	@net=$${COMPOSE_PROJECT_NAME:-$(GATE_PROJECT)}_herd-net; \
	auth_cid=$$(docker compose ps -q auth 2>/dev/null); \
	if [ -z "$$auth_cid" ]; then \
		echo "No running auth container for project $${COMPOSE_PROJECT_NAME:-$(GATE_PROJECT)} (docker compose ps -q auth returned nothing)."; \
		echo "This target recreates an ALREADY-RUNNING gate stack's auth service; it does not start one."; \
		echo "Bring the target stack up first (e.g. make _master-stack-up / make up), or check COMPOSE_PROJECT_NAME."; \
		exit 1; \
	fi; \
	config_cid=$$(docker compose ps -q config 2>/dev/null); \
	if [ -n "$$config_cid" ] && \
		docker compose exec -T config test -f /data/herd-config/config.json 2>/dev/null && \
		! docker compose exec -T config test -f /data/herd-config/config.bootstrapped 2>/dev/null; then \
		echo "This stack's config.json was saved through the config UI (no config.bootstrapped marker)."; \
		echo "Per herd_common.config_loader precedence it now outranks environment variables, so this target's AUTH_METHOD=oidc / OIDC_* overrides would be silently ignored."; \
		echo "Restore config.bootstrapped, or clear the relevant keys via the config UI, then retry."; \
		exit 1; \
	fi; \
	oidc_started=0; \
	if ! docker ps --format '{{.Names}}' | grep -q '^oidc-test$$'; then \
		echo "Starting infra/oidc-test (OIDC test provider)..."; \
		HERD_GATEWAY_BIND=$(GATEWAY_BIND) HERD_TEST_OIDC_PORT=$(HERD_TEST_OIDC_PORT) $(OIDC_COMPOSE) up -d --wait || { $(call lab_start_failed,OIDC test provider,$(OIDC_COMPOSE)); $(OIDC_COMPOSE) down -v --remove-orphans; exit 1; }; \
		oidc_started=1; \
	else \
		echo "OIDC test provider already running; leaving it up afterward."; \
	fi; \
	connect_out=$$(docker network connect --alias oidc-test "$$net" oidc-test 2>&1); \
	rc=$$?; \
	if [ $$rc -ne 0 ] && ! echo "$$connect_out" | grep -qi "already"; then \
		echo "$$connect_out"; \
		echo "Failed to connect oidc-test to $$net"; \
		if [ "$$oidc_started" = 1 ]; then $(OIDC_COMPOSE) down -v --remove-orphans; fi; \
		exit 1; \
	fi; \
	wait_auth_healthy() { \
		to=$$1; s=$$(date +%s); \
		cid=$$(docker compose ps -q auth); \
		until [ "$$(docker inspect -f '{{.State.Health.Status}}' "$$cid" 2>/dev/null)" = "healthy" ]; do \
			n=$$(date +%s); \
			if [ $$((n - s)) -gt $$to ]; then \
				echo "Timed out after $${to}s waiting for gate auth to report healthy"; \
				return 1; \
			fi; \
			sleep 2; \
		done; \
		echo "Gate auth healthy after $$(( $$(date +%s) - s ))s"; \
	}; \
	restore() { \
		rc=$$?; \
		$(HUNG_UP_TERMINAL_TO_NULL); \
		if [ "$$rc" = 0 ] && [ "$$#" != 0 ]; then rc=1; fi; \
		echo ""; \
		echo "=== Restoring gate auth to local mode ==="; \
		docker compose up -d --no-deps --force-recreate auth; \
		wait_auth_healthy 90 || true; \
		docker network disconnect "$$net" oidc-test 2>/dev/null || true; \
		if [ "$$oidc_started" = 1 ]; then $(OIDC_COMPOSE) down -v --remove-orphans; fi; \
		exit $$rc; \
	}; \
	trap restore EXIT; trap 'restore signal' INT TERM HUP; \
	echo "" && echo "=== Recreating gate auth in OIDC mode ===" && \
	AUTH_METHOD=oidc \
		OIDC_ISSUER=http://oidc-test:5556/dex \
		OIDC_CLIENT_ID=herd \
		OIDC_CLIENT_SECRET=herd-oidc-test-client-secret \
		OIDC_REDIRECT_URI=$(OIDC_STACK_REDIRECT_URI) \
		OIDC_REQUIRE_HTTPS=false \
		OIDC_PROVIDER_NAME=Dex \
		OIDC_BREAK_GLASS_LOCAL_SUPERADMIN=false \
		docker compose up -d --no-deps --force-recreate auth && \
	wait_auth_healthy 90 && \
	echo "" && echo "=== OIDC integration tests against the gate stack ===" && \
	HERD_INTEGRATION_OIDC=1 \
		HERD_TEST_OIDC_HOST=$(HERD_TEST_OIDC_HOST) \
		HERD_TEST_OIDC_PORT=$(HERD_TEST_OIDC_PORT) \
		uv run pytest tests/integration/test_oidc_auth.py -v --timeout=60 -p no:randomly && \
	if [ "$(OIDC_STACK_LOAD)" != "0" ]; then \
		echo "" && echo "=== OIDC sign-in load (locust OidcLoginUser, 30 s) ===" && \
		(cd tests/load && HERD_LOAD_OIDC=1 \
			HERD_TEST_OIDC_HOST=$(HERD_TEST_OIDC_HOST) \
			HERD_TEST_OIDC_PORT=$(HERD_TEST_OIDC_PORT) \
			uv run locust -f locustfile.py OidcLoginUser --host $(LOAD_HOST) \
				--headless -u 5 -r 5 --run-time 30s --csv "$(HERD_LOAD_RESULTS_DIR)/oidc"); \
	else \
		echo "" && echo "=== Skipping the OIDC sign-in load (OIDC_STACK_LOAD=$(OIDC_STACK_LOAD)) ==="; \
	fi && \
	echo "" && echo "=== OIDC browser e2e against the gate stack ===" && \
	HERD_E2E_OIDC=1 \
		HERD_TEST_OIDC_HOST=$(HERD_TEST_OIDC_HOST) \
		uv run pytest tests/e2e/test_oidc_login_playwright.py -v --tb=short -p no:randomly

## --- Coverage ---

# -- Coverage -----------------------------------------------------------------
#
# Per-service `coverage-<svc>` and the aggregator `coverage` are generated from
# SERVICES. common uses --cov=herd_common; all others use --cov=app.
#
# Set COV_XML=1 to additionally emit a coverage-<svc>.xml report at the repo
# root for each service (used by CI as both the test gate and artifact source).
#
# Every suite these targets run, test-root included, passes --durations=25, so each log
# ends with the 25 slowest test phases of the suite (issue #1773).

coverage: test-root coverage-restarter coverage-ai-mock  ## Run every backend suite under coverage (COV_XML=1 emits xml)
	@$(SUITE_LOOP) 'for svc in $(SERVICES); do \
		pkg=app; [ "$$svc" = "common" ] && pkg=herd_common; \
		echo ">>> coverage $$svc ($$pkg)"; \
		xml=; [ -n "$$COV_XML" ] && xml="--cov-report=xml:$(subst ','\'',$(CURDIR))/coverage-$$svc.xml"; \
		(cd services/$$svc && $(subst ','\'',$(call suite_bound,coverage-$$svc))uv run pytest tests/ -v --durations=25 --cov=$$pkg --cov-report=term $$xml) || exit $$?; \
	done'

# Parallel-friendly aggregator: each service is its own make target, so
# `make -j4 coverage-parallel COV_XML=1` runs four suites at once (each suite
# runs in its own service dir, so .coverage data files never collide). The release
# gate runs it, and CI runs the same suites in three shards (coverage-shard-*, below);
# `coverage` keeps the sequential loop for readable local output.
coverage-parallel: test-root coverage-restarter coverage-ai-mock $(addprefix coverage-,$(SERVICES))  ## coverage, parallel-safe via make -j (the release gate)

# Per-service coverage. Default emits an html report for local browsing;
# COV_XML=1 swaps it for the xml report CI uploads (coverage-<svc>.xml at the
# repo root), keeping coverage-parallel and coverage byte-identical artifacts.
# COV_HTML=0 drops the html report and nothing else, so the command is the one the
# `coverage` loop runs for that service (the release gate sets it).
COV_HTML ?= 1
$(addprefix coverage-,$(SERVICES)):
	cd services/$(@:coverage-%=%) && $(SUITE_BOUND)uv run pytest tests/ -v --durations=25 \
		--cov=$(call cov_pkg,$(@:coverage-%=%)) --cov-report=term \
		$(if $(COV_XML),--cov-report=xml:$(CURDIR)/coverage-$(@:coverage-%=%).xml,$(if $(filter 0,$(COV_HTML)),,--cov-report=html))

# The restarter's suite under coverage of its one module, the way coverage-<svc>
# runs a service: html by default, coverage-restarter.xml at the repo root with
# COV_XML=1 (CI's coverage artifact picks it up with the others).
coverage-restarter:  ## Run the restarter's suite under coverage (COV_XML=1 emits xml)
	cd infra/restarter && $(SUITE_BOUND)uv run pytest tests/ -v --durations=25 --cov=restarter --cov-report=term \
		$(if $(COV_XML),--cov-report=xml:$(CURDIR)/coverage-restarter.xml,--cov-report=html)

# The AI mock's suite under coverage of its one module, the same way.
coverage-ai-mock:  ## Run the AI mock's suite under coverage (COV_XML=1 emits xml)
	cd infra/ai-mock && $(SUITE_BOUND)uv run pytest tests/ -v --durations=25 --cov=ai_mock --cov-report=term \
		$(if $(COV_XML),--cov-report=xml:$(CURDIR)/coverage-ai-mock.xml,--cov-report=html)

# The release gate's backend phase: the suites `coverage` runs one after another,
# run at once. `coverage-parallel` names the same targets (test-root, the restarter,
# the AI mock, then one per SERVICES entry), and COV_HTML=0 gives each service suite
# the command the `coverage` loop gives it; the restarter and the AI mock run as they
# do under `coverage`, where they are prerequisites too. `-Otarget` holds each suite's
# output until the suite ends and then prints it whole, so suites never interleave,
# and make's `*** [Makefile:LINE: coverage-<svc>] Error N` line names a failing one.
# Without -k, as with the loop, a failure starts no suite not started yet; with
# GATE_JOBS at the number of suites every suite has started by then.
#
# GATE_JOBS defaults to the host's core count, capped at the number of suites (more
# jobs start nothing). SUITE_SECONDS, set here to GATE_SUITE_SECONDS on the parallel
# make's command line, gives every suite of the phase a bound (SUITE_BOUND, below): a
# suite still running after that many seconds is stopped, a line naming it is printed,
# and its target fails with `Error 124`, so a hung suite fails the phase instead of
# stalling it silently behind -Otarget. 1800 s is about four times the slowest suite
# (execution, about 7 minutes). The phase's first line stops it, before any suite
# starts, when GATE_SUITE_SECONDS is empty or anything but a whole number of seconds
# above 0 with no leading zero (an empty value would otherwise give every suite no
# bound at all).
#
# The parallel make itself runs through the same script, with no bound. A parallel GNU
# make that a SIGINT or SIGTERM ends does not always wait for all its running recipes
# (on this host one exited with 12 of the 16 suites' scripts still running), so they
# could still be stopping their suites after the gate's make had exited. The
# outer script sends the signal on to that make's whole process group, the suites'
# scripts included, and waits (up to its 60 s grace, twice theirs) until every one of
# them has ended before it ends, so no suite runs on once the gate's make has exited.
SUITE_PARALLEL_TARGETS = test-root coverage-restarter coverage-ai-mock $(addprefix coverage-,$(SERVICES))
GATE_JOBS ?= $(shell n=$$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4); m=$(words $(SUITE_PARALLEL_TARGETS)); if [ "$$n" -lt "$$m" ]; then echo "$$n"; else echo "$$m"; fi)
GATE_SUITE_SECONDS ?= 1800

# Every backend suite runs through scripts/run_bounded.py (issue #1742): the recipe of
# test-root, test-restarter, test-ai-mock, each test-<svc> (test-integration-service
# for integration), coverage-restarter, coverage-ai-mock, and each coverage-<svc> starts
# its suite with $(SUITE_BOUND), and each suite of the `test` and `coverage` loops
# starts with $(call suite_bound,<target>-<svc>). Make sends a SIGTERM it gets on to
# the shell of the recipe it is running and to nothing below it; `exec` puts the script
# where that shell was, and the script sends a SIGINT, SIGTERM, SIGHUP, or SIGQUIT it
# gets on to its suite's process group and ends what the suite left in that group, so
# a SIGTERM to make alone leaves no pytest running. Two things it cannot reach, as
# before: a child the suite's code under test starts in a session of its own (the
# execution driver sandbox's child, ai-orchestrator's capped child), which can run on
# until it ends by itself or by a resource limit it runs under, and anything after a
# SIGKILL to make, which make cannot pass on, so the script and its suite run on. A
# suite that dies by signal N that the script did not send it (a crash, a kill of the
# suite alone) makes make print `Error 128+N` (137 for SIGKILL, 143 for SIGTERM): the
# script reports it as a shell does. A loop cannot `exec` (it has more suites to
# start), so SUITE_LOOP runs the whole loop as a shell of its own under the script,
# which sends the signal on to that shell and to each suite's own script; `|| exit
# $$?` still ends the loop with the failing suite's status, which the script passes
# on, so make's `Error N` line is unchanged. Without SUITE_SECONDS on make's
# command line no suite has a bound: SUITE_SECONDS is read only when its origin is
# `command line` (a parent make passes that on to its sub-makes), so one in the
# environment, a developer's or CI's, adds nothing; given there, it bounds each suite,
# never a loop as a whole. Suites run in a session of their own, so Ctrl-C reaches a
# suite only through the script, once, and Ctrl-Z stops make and the script but not
# the suite. The recipes need `python3` on PATH (FRESH_SETUP.md lists it). The
# script's path is single-quoted, each `'` in the checkout's path written `'\''`, and a
# loop's suites quote it once more with `$(subst ...)` for the loop's own single
# quotes (the `coverage` loop's COV_XML report path too), so a checkout path that holds
# a space, a quote, a `$`, or a backquote reaches python3 as one word. Only the COV_XML
# report paths are written as before: unquoted in the suite targets (a space splits
# one, a quote breaks it), and double-quoted in the `coverage` loop's `xml=` line (a
# double quote or a backquote breaks the line, and a `$` is expanded).
suite_bound = $(if $(1),exec python3 -I '$(subst ','\'',$(CURDIR))/scripts/run_bounded.py' $(if $(filter command line,$(origin SUITE_SECONDS)),$(if $(SUITE_SECONDS),--seconds $(SUITE_SECONDS) ))--name $(1) -- )
SUITE_BOUND = $(call suite_bound,$@)
SUITE_LOOP = exec python3 -I '$(subst ','\'',$(CURDIR))/scripts/run_bounded.py' --grace 60 --name $@ -- $(SHELL) $(.SHELLFLAGS)
_gate-backend-coverage:
	@case '$(GATE_SUITE_SECONDS)' in ''|0*|*[!0-9]*) echo "_gate-backend-coverage: GATE_SUITE_SECONDS is '$(GATE_SUITE_SECONDS)'; it must be a whole number of seconds above 0 with no leading zero (default 1800). No suite was started." >&2; exit 2;; esac
	exec python3 -I $(CURDIR)/scripts/run_bounded.py --grace 60 --name $@ -- \
		$(MAKE) -j$(GATE_JOBS) -Otarget coverage-parallel COV_HTML=0 SUITE_SECONDS=$(GATE_SUITE_SECONDS)

# CI's backend shards (issue #1773): the suites of coverage-parallel split over three
# jobs of .github/workflows/ci.yml, one target each, run with COV_XML=1. The `backend`
# check passes only when all three jobs passed. The rest is computed, so a service added
# to SERVICES lands in it and no suite can be left out; to move a suite, name it in one
# of the first two lists. The measured suite times the split rests on are in
# docs/specs/DEVELOPMENT.md ("The backend shards"), and
# tests/unit/test_gate_ci_parity_wiring.py pins that the three together print exactly
# the commands coverage-parallel prints, each once.
SHARD_GUARDS := test-root
SHARD_EXECUTION := coverage-execution
SHARD_REST = $(filter-out $(SHARD_GUARDS) $(SHARD_EXECUTION),$(SUITE_PARALLEL_TARGETS))
coverage-shard-guards: $(SHARD_GUARDS)  ## CI shard: the repo-root unit tests
coverage-shard-execution: $(SHARD_EXECUTION)  ## CI shard: the execution suite under coverage
coverage-shard-rest: $(SHARD_REST)  ## CI shard: every other backend suite under coverage

coverage-frontend:  ## Run the frontend suite under coverage
	cd frontend && npx vitest run --coverage

# -- Dev shells ---------------------------------------------------------------
#
# Per-service `shell-<svc>` is generated from DB_SERVICES (the services worth
# poking around inside). config is DB-less so it has no shell target;
# ai-orchestrator is DB-backed and is included.

$(addprefix shell-,$(DB_SERVICES)):
	docker compose exec $(@:shell-%=%) bash

## --- Local dev (without Docker) ---

# -- Local dev (without Docker) -----------------------------------------------

install:  ## Install Python deps (uv sync --all-extras)
	uv sync --all-extras

frontend-install:  ## Install frontend deps (npm install)
	cd frontend && npm install

frontend-dev:  ## Run the Vite dev server
	cd frontend && npm run dev

# The manual's search index (issue #1298): docs/manual/assets/search-index.js is
# generated from docs/manual/*.html, so rerun this after ANY manual page edit and
# commit both. tests/unit/test_manual_search_index.py fails while it is stale.
manual-index:  ## Regenerate the manual's search index after a manual page edit
	uv run python scripts/build_manual_search_index.py

# The manual's real screenshots: scripts/manual_shots.py signs in to the running seeded
# stack at E2E_HOST_BASE_URL (exported above from HERD_GATEWAY_BIND) as each figure's
# seeded account, reaches the figure's state with steps that save nothing (every write
# request is blocked, save one the stack must refuse, a spec's expect_refused), and
# rewrites the image and the block between the figure's markers. The check target
# verifies the markers, that every figure's state is reachable, and that every pinned
# element exists and is visible; it writes no file and compares neither
# the images nor the pin positions. Two captures close together on the same data are
# byte-identical; captures hours apart may not be (hours and dates on the screens move).
# MANUAL_SHOTS_ARGS passes options, e.g. MANUAL_SHOTS_ARGS="--only <page>/<figure>".
# Under STACK both targets read that stack (E2E_HOST_BASE_URL is the stack's), and
# MANUAL_SHOTS_ARGS may carry only --only options (its unexpanded text is judged and
# pinned, see STACK_ARGS_REFUSED), so no --base-url given in it can beat that URL.
# Specs: scripts/manual_shot_specs/<page>/<figure>.toml; docs/specs/DEVELOPMENT.md.
manual-screenshots:  ## Capture the manual's real screenshots from the running seeded stack
	uv run python scripts/manual_shots.py $(MANUAL_SHOTS_ARGS)

manual-screenshots-check:  ## Check each manual figure's state and pinned elements on the running seeded stack (no image compare), writing no file
	uv run python scripts/manual_shots.py --check $(MANUAL_SHOTS_ARGS)

## --- Lint and format ---

# -- Lint and format ----------------------------------------------------------
#
# Lint and format cover services/, the repo-root Python in ROOT_PY, and the
# frontend. CI mirrors this (ruff check + ruff format --check over the same
# paths), so a style violation in a root script fails locally and in CI.

lint:  ## Lint backend (services/ + root scripts) and frontend
	uv run ruff check services/ $(ROOT_PY)
	cd frontend && npx eslint src tooling --max-warnings 0

format:  ## Format and autofix backend Python (services/ + root scripts)
	uv run ruff format services/ $(ROOT_PY)
	uv run ruff check --fix services/ $(ROOT_PY)

## --- Cleanup ---

# -- Cleanup ------------------------------------------------------------------

# The cache purge prunes ./.claude, which can hold other checkouts (agent
# worktrees under .claude/worktrees/) whose caches and coverage are not this
# checkout's to delete. The files go through `-exec rm`, not `-delete`, because
# -delete implies -depth, under which find ignores -prune.
clean:  ## Stop the stack (KEEPING volumes/data) and remove caches/coverage artifacts
	docker compose --profile e2e down --remove-orphans
	find . -path ./.claude -prune -o -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -path ./.claude -prune -o -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	find . -path ./.claude -prune -o -type d -name .ruff_cache -exec rm -rf {} + 2>/dev/null || true
	find . -path ./.claude -prune -o -type d -name htmlcov -exec rm -rf {} + 2>/dev/null || true
	find . -path ./.claude -prune -o -type f -name coverage.xml -exec rm -f {} + 2>/dev/null || true
	find . -path ./.claude -prune -o -type f -name .coverage -exec rm -f {} + 2>/dev/null || true

# Pre-gate cleanup for master/everything. Both compose projects publish the same
# host ports, so the dev stack must be STOPPED before the gate stack can boot;
# stopping without -v is what preserves the dev volumes (data and seed) across a
# gate run. The gate project itself is purged WITH volumes so every gate is born
# on a fresh database.
gate-clean: clean  ## Stop the dev stack (data kept), purge any stale gate-project stack
	$(GATE_COMPOSE) --profile e2e down -v --remove-orphans

clean-data:  ## DESTRUCTIVE: tear down the dev stack INCLUDING volumes (the pre-gate-isolation `make clean`)
	docker compose --profile e2e down -v --remove-orphans
