# HERD: Hardware Environment Replication and Deployment

HERD is a booking system for a company's shared test equipment. It shows what exists, who has it, and when it is free.

Companies keep rooms full of expensive test equipment that their engineers share. Most of the time nobody can say what is in the room, who is using it, or when it will be free. HERD answers those questions, and lets an engineer book the equipment and have it connected from their desk.

A lab reservation and topology management platform, built lab-first rather than adapted from a ticketing or asset-management tool.

## New here? Start with the [User Manual](https://vendrabuck.github.io/HERD/manual/)

## Why HERD exists

Every organization that runs a lab hits the same two questions and cannot answer them:

1. **"Do we have a lab? How do I use it?"** Engineers lose days looking for equipment, tracking down who owns a rack, and waiting on informal approvals. The answer is usually a spreadsheet or a wiki page that does not scale past one team.
2. **"What was done in the lab, by whom, on what, for how long?"** Finance cannot defend the lab budget at planning time. Leadership cannot justify new capex. The lab is a black hole.

HERD is the front door for both. Any employee can browse the inventory, build a topology, reserve equipment, and use it without tribal knowledge. Leadership gets utilization reporting by user, device, topology type, day, and group, with CSV export, so the budget conversation has data behind it.

The differentiator is the **AI topology pipeline**. A user describes what they need in plain language, optionally attaching a support case PDF or a test specification. The model proposes roles and templates against live inventory, and the orchestrator resolves those roles to concrete devices that the live cabling graph can actually connect, checking wireability again against the saved canvas before any reservation exists. A human reviews the proposal as ghost nodes on the canvas. On Accept, the orchestrator creates the topology, saves and validates its canvas, and books the reservation, deleting the new topology if any of those steps fails. It can then push per-device configurations through the execution service, recording each push's result without undoing the booking.

Industry classification: inventory control, automation, and work efficiency. HERD is not a security product.

## Why lab gear sits idle

People hold equipment they are not using for a sensible reason. Nothing promises the gear will be there tomorrow, and giving it back means rebuilding the setup later. A calendar cannot fix that, because a calendar only records who asked first.

HERD helps with the first of those, and with seeing what is used. When a device you want is taken, the booking dialogs mark it Busy and say when it is free again. A reservation's holder and admins see its reserved device-hours against the hours in which an action through HERD touched its devices. A holder running a long unattended test can declare it, and the declaration is shown beside that figure.

The figure covers only work done through HERD. A session opened directly on a device is not seen, and the reservation's Details tab and the Reporting page say so.

## What it looks like

![Topology editor on a seeded topology: a Layer 3 switch at the top linked to two routers, each linked to one more router below it, every line labelled with its layer and hop count](docs/manual/assets/shots/user-topology/editor.png)

*The topology editor on the seeded Spine-leaf topology: the L1, L2, and L3 edge-layer picker and the Use AI, Reserve Topology, Save, and History actions in the toolbar, the equipment palette on the left, and five devices on the canvas with each line labelled by its layer and hop count.*

| Inventory | Sign-in |
|---|---|
| ![Inventory list as an admin sees it](docs/img/inventory.png) | ![Sign-in page](docs/img/login.png) |

*The inventory list with its search and status, template, and topology filters; the sign-in page.*

The inventory and sign-in captures are of the seeded stack a passing `make everything` leaves running, taken in a headless browser at 1440 by 900 (the sign-in capture is cropped to the form); the editor capture is the manual's own figure, taken from the stack `make seed-manual` builds. Every name in them comes from the seed or the test suites and is fictional.

What HERD does, feature by feature, is in [FEATURES.md](FEATURES.md); what is planned is in [PLANNED_FEATURES.md](PLANNED_FEATURES.md).

## Quickstart

You need Docker Compose 2.27.1 or later, GNU make, `openssl`, `python3` 3.9 or later, and [uv](https://docs.astral.sh/uv/) for `make seed` (install it with `curl -LsSf https://astral.sh/uv/install.sh | sh`).

```bash
git clone https://github.com/vendrabuck/HERD.git && cd HERD
make init   # writes .env with generated secrets; prints the superadmin email and password once
make up     # makes a self-signed TLS certificate if there is none, then builds and starts the stack
make seed   # recommended for a first look: demo users, devices, cabling, and topologies
```

The first `make up` builds 14 images from source: expect about 1 GB of downloads and 10 to 15 minutes on an ordinary connection, then about 2 GB of memory and up to about 4 GB of disk for the running stack. These four commands are all a first look needs; [FRESH_SETUP.md](FRESH_SETUP.md) is the reference for every prerequisite and option.

Open `https://localhost`, accept the certificate warning (or trust the certificate, [FRESH_SETUP.md](FRESH_SETUP.md) step 3), and sign in with the email and password `make init` printed; `make up` and `make seed` each end by printing the address and what to do next; when that address is `localhost`, the same line says how to reach HERD from another machine. If HERD runs on another machine than your browser (a lab server you reach over SSH, for example), open `https://<that machine's address>` instead of `https://localhost`: the stack answers on every IPv4 address of its host unless `HERD_GATEWAY_BIND` names one ([FRESH_SETUP.md](FRESH_SETUP.md) step 2). A fresh clone has no `.gitignore`, so keep `.env` out of any commit.

AI planning (the Use AI button) is off until you set a provider in `.env`: `AI_API_KEY` for the Anthropic API, or `AI_PROVIDER=openai_compat` with `AI_BASE_URL` and `AI_MODEL` for a local model such as Ollama, which is free. [docs/AI_PROVIDERS.md](docs/AI_PROVIDERS.md) has the steps.

## Architecture

The React frontend talks to Traefik, which terminates TLS and routes each `/api/<service>` prefix to one of twelve FastAPI services. Each service has its own container and tests, and each of the eleven with a database owns its own PostgreSQL 16 schema and Alembic migrations. Services never join across schemas; they refer to each other's rows by UUID, checked over HTTP. A state change that another service must see is written to a transactional outbox in the same database transaction and relayed to NATS JetStream, where durable consumers with dead-letter subjects pick it up.

| Service | Owns |
|---|---|
| auth | Sign-in (local, LDAP or Active Directory, OpenID Connect), JWTs, roles, users, user groups |
| inventory | Templates, devices, ports, driver packages, device groups, hypervisors |
| reservations | The reservation lifecycle, conflict detection, the expiration sweep, reporting |
| cabling | Connections, topology canvases and versions, pathfinding, reservation forks |
| acl | Resource-level grants on devices, topologies, reservations, and secrets |
| execution | The driver sandbox, health polling, L1, L2, and L3 wiring reconcile |
| ai-orchestrator | AI topology generation, the reservation assistant, recipe drafting |
| user-profile | Per-user preferences |
| notifications | In-app notifications, email, chat, and webhook channels |
| integration | The versioned `/api/v1` automation API and outbound webhooks |
| secrets | An encrypted-at-rest credential store |
| config | The first-start configuration page; no database |

Three roles: user, admin, and superadmin ([docs/ROLES.md](docs/ROLES.md)). The reservation state machine, the event flows, and the trade-offs of running twelve services instead of one are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md); the design decisions are the ADRs in [docs/design/](docs/design/).

## How it is built and tested

HERD is tested at five levels.

| Level | What runs | Where it runs |
|---|---|---|
| Unit | 13 backend pytest suites (the twelve services plus the shared `common` package), those with a database on in-memory SQLite; the frontend's vitest suite, run twice, under UTC and under `America/Los_Angeles`; the repo-root suite under `tests/unit/` (140 test modules on 2026-12-23): guards that scan the code for conventions, plus tests of the scripts, seed tools, and checked-in drivers | every pull request |
| Functional | Each service's suite drives its own HTTP API in process; OpenAPI contract snapshots under `tests/contract/` fail when an endpoint or a schema field is added or removed, a field's required flag changes, or a non-nullable field changes type | every pull request |
| Integration | Cross-service tests under `tests/integration/` against a running stack; the live-PostgreSQL suites (`services/*/tests/*_live_pg.py`, 68 on 2026-12-23) for races, locks, and migration parity on a real database | the cross-service tests and the migration parity suite on every pull request; all of them in the nightly and the release gate |
| Stress and load | Locust under `tests/load/`, headless, with p95 latency budgets on the request types it sees often enough to judge (`tests/load/p95_budgets.json`, [docs/LOAD_TESTING.md](docs/LOAD_TESTING.md)) | the nightly, the release gate |
| Browser end-to-end | Selenium and Playwright under `tests/e2e/`: a smoke pass over every routed page; the tests that need an empty stack on an unseeded one, then the whole suite on a seeded one | smoke on every pull request; full suite in the nightly and the release gate |

- **Pull request CI.** The CI workflow runs seven jobs on each pull request, and CodeQL analyzes each one as well. `backend`, `frontend`, and `integration` are required checks (`backend` passes when the three jobs that share the backend suites passed); `nos-dialect`, which drives real Nokia SR Linux and FRRouting nodes from the checked-in lab, is advisory. A pull request merges only when every check is green, advisory ones included. A pull request that touches only documents runs only the repo-root guards.
- **The release gate**, `make everything`, runs all of the above on a fresh stack in one pass, plus coverage, the live LDAP and OpenID Connect labs, and the network-OS lab. It passed on `4f299aad`, the commit tagged `v0.9.2`, on 2026-12-21: 67,816 test executions across 84 pytest sessions and 2 vitest runs, none failed.
- **The nightly** (`.github/workflows/nightly.yml`) runs the heavy suites that pull request CI skips, every day at 08:00 UTC.
- **As-built specifications.** Ten area specifications under [docs/specs/](docs/specs/README.md) held 2,241 numbered rules on 2026-12-23 (for example `RES-STATUS-3`). Each rule still in force names the code that enforces it and the test that pins it, and a rule with no test says so. A drift guard, `tests/unit/test_spec_references.py`, fails the build when a spec names a path, symbol, or test that no longer exists.
- **Mutation testing.** Mutation scores (mutants killed over killed plus survived) measured between 2026-11-28 and 2026-12-04: reservations 0.843, inventory 0.869, execution 0.780. Those were the first three services measured; a first pass over every other backend suite had run by 2026-12-20, and its scores are not published here yet. A pull request that fixes a test carries a mutation proof: the test fails with the guarded code changed and passes without it.
- **Adversarial review.** The merge rule for a code change is adversarial review: a reviewer tries to break it before it merges, and a new guard is attacked in both directions, with a broken input that should fail and an honest change that should pass. Dependency bumps merge on green checks.

How to write and run tests at each level is in [docs/specs/TESTING.md](docs/specs/TESTING.md); the gates, CI, and release procedure are in [docs/specs/DEVELOPMENT.md](docs/specs/DEVELOPMENT.md); known gaps are in [docs/GAPS.md](docs/GAPS.md).

## Documentation

- Users: the [User Manual](https://vendrabuck.github.io/HERD/manual/), [docs/USER_GUIDE.md](docs/USER_GUIDE.md), [docs/TOPOLOGY_EDITOR.md](docs/TOPOLOGY_EDITOR.md), [docs/AI_GENERATE.md](docs/AI_GENERATE.md)
- Administrators: [docs/ADMIN_HANDBOOK.md](docs/ADMIN_HANDBOOK.md), [docs/ROLES.md](docs/ROLES.md), [docs/OPERATIONS.md](docs/OPERATIONS.md), [docs/ENV_VARS.md](docs/ENV_VARS.md), [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md), [docs/SIMULATED_LAB_GUIDE.md](docs/SIMULATED_LAB_GUIDE.md)
- Automation: [docs/EXTERNAL_API.md](docs/EXTERNAL_API.md), [docs/BULK_IMPORT_EXPORT.md](docs/BULK_IMPORT_EXPORT.md)
- Driver authors and contributors: [CONTRIBUTING.md](CONTRIBUTING.md), [docs/DRIVERS.md](docs/DRIVERS.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/specs/](docs/specs/README.md), [docs/specs/CONVENTIONS.md](docs/specs/CONVENTIONS.md), [docs/MANUAL_TESTING.md](docs/MANUAL_TESTING.md)
- History and security: [CHANGELOG.md](CHANGELOG.md), [SECURITY.md](SECURITY.md)

## Author

HERD is designed and built by Lane Nelms ([LinkedIn](https://www.linkedin.com/in/lane-nelms/), [GitHub](https://github.com/vendrabuck)).

## License

Apache 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE). Participation is covered by the [Code of Conduct](CODE_OF_CONDUCT.md).
