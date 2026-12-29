# Contributing to HERD

Thank you for looking. This file says how to set up, how to test, and what a pull request carries. The full rules are in [docs/specs/DEVELOPMENT.md](docs/specs/DEVELOPMENT.md) (install, run, the gates, CI, releases) and [docs/specs/TESTING.md](docs/specs/TESTING.md) (writing and running tests at every level). Participation is covered by the [Code of Conduct](CODE_OF_CONDUCT.md). Report a suspected vulnerability privately, as [SECURITY.md](SECURITY.md) describes, never in a public issue.

## Set up

1. Follow [FRESH_SETUP.md](FRESH_SETUP.md) to get a stack running: `make init`, then `make up`.
2. For local tests and linting, install the Python and frontend dependencies: `make install` (`uv sync --all-extras`) and `make frontend-install`. The frontend needs Node.js 22.22.2 or later and npm 11.11.0 or later; `frontend/.npmrc` sets `engine-strict`, so an older toolchain is refused.
3. The repository tracks no `.gitignore`, so a fresh clone or fork has no ignore rules. Put the patterns you need in `.git/info/exclude` (`.env`, `__pycache__/`, `node_modules/`, `.venv/`, and the others [DEVELOPMENT.md](docs/specs/DEVELOPMENT.md) lists under "Git, GitHub, and worktree gotchas"), and stage files by name rather than with `git add -A`.

A bare `make` prints every target with a one-line description.

## Run the tests

| Command | What it runs | Needs a stack |
|---|---|---|
| `make test` | The 13 backend suites (the twelve services plus `common`), the repo-root suite under `tests/unit/`, the restarter, and the AI mock | no |
| `make test-<svc>` | One backend suite, for example `make test-inventory`; the integration service's own suite is `make test-integration-service` | no |
| `cd services/<svc> && uv run pytest tests/test_x.py::test_name -v` | One backend test | no |
| `make test-frontend`, `make test-frontend-tz` | The vitest suite, under the host's time zone and under `America/Los_Angeles` (CI runs both) | no |
| `make lint`, `make format` | ruff and eslint; `make format` rewrites files, while CI runs `ruff format --check` over the whole repository | no |
| `make test-integration`, `make test-contract` | Cross-service tests and the OpenAPI contract snapshots | yes |
| `make test-e2e`, then `make test-e2e-stop` | The Selenium and Playwright browser suite | yes |
| `make test-smoke` | The Playwright smoke pass over every routed page | yes |
| `make master-quick` | The fast gate: lock check, format, lint, unit, frontend, image build | no |
| `make everything` | The release gate: every level above on a fresh stack, plus coverage, the LDAP, OpenID Connect, and network-OS labs, a seeded e2e pass, and load | builds its own |

Every pytest configuration in the repository turns a warning into a failure. The live-PostgreSQL suites (`*_live_pg.py`) connect only to the database `HERD_TEST_PG_DSN` names and skip when it is unset; never point it at a database you care about ([TESTING.md](docs/specs/TESTING.md), "pg-live suites"). `make everything` needs `AUTH_METHOD=local` in `.env`; [DEVELOPMENT.md](docs/specs/DEVELOPMENT.md) explains how to run it detached and how to read its result.

## What a pull request carries

- **Tests with the code.** Non-trivial logic lands with tests at the level the change touches, written to the rules in [TESTING.md](docs/specs/TESTING.md): test the failure modes as well as the happy path, and seed a row that must not match beside the one that must. A feature of meaningful size plans its tests at all five levels (unit, functional, integration, stress and load, browser end-to-end) and says which level does not apply and why.
- **A mutation proof for a fixed test.** A pull request that fixes a test shows that the test fails with the guarded code changed and passes without it ([TESTING.md](docs/specs/TESTING.md), "The mutation-proof bar"). Do the mutation in your working tree or a scratch plugin, never in a committed file.
- **A changelog fragment.** Add one file under `changelog.d/`, named `<number>-<slug>.md` after the issue or pull request (or `<slug>.md` when there is neither), holding one `- <Kind>: <text>` line per entry, the Kind one of Fixed, Added, Changed, Security, Upgrade, Tests, Docs, Manual, Build, or CI. Do not edit `CHANGELOG.md`. [changelog.d/README.md](changelog.d/README.md) has the format, and `tests/unit/test_changelog_fragments.py` checks it.
- **The specification update.** A behavior change updates its area's specification under [docs/specs/](docs/specs/README.md) in the same pull request: a new or changed rule names the code that enforces it and the test that pins it. `tests/unit/test_spec_references.py` fails on a path, symbol, or test name that does not exist.
- **The settings wiring.** A new setting needs its Settings field, its line in `docker-compose.yml`, and a row in [docs/ENV_VARS.md](docs/ENV_VARS.md); `tests/unit/test_compose_settings_wiring.py` checks the first two, and `tests/unit/test_env_vars_default_column.py` checks, for a field that has a default and is set through one variable, that the row exists and that its `Default` cell states the Settings default.
- **The function size budget.** A product function (Python under `services/*/app/`, `services/common/herd_common/`, and `drivers/`) stays within 100 code lines and complexity 20, and one already over a limit, listed in `tests/unit/function_budget.txt`, does not grow without a reason in its line; `tests/unit/test_function_budget.py` checks it, and [DEVELOPMENT.md](docs/specs/DEVELOPMENT.md), "Function size budget", says what to do when it fails.
- **The style rules.** Every tracked file, commit messages included: no em-dashes (use a colon, semicolon, or comma), no box-drawing characters, no bullet characters or arrows (use `-`, `,`, or the word `to`), no emojis, and a password input's placeholder is `"password"`.
- **A verification story.** The pull request template asks what you ran and what it printed. Name the commands and their results, and say plainly what you could not run.

## How a pull request merges

- `main` is protected: every change arrives through a pull request, and the `backend`, `frontend`, and `integration` checks are required. A pull request that touches only documents runs CI in a docs-only mode in which every job still reports ([DEVELOPMENT.md](docs/specs/DEVELOPMENT.md), "CI, nightly, and CodeQL").
- A pull request merges only when every check is green, the advisory `nos-dialect` job included. Never on red or pending.
- Every code change is reviewed adversarially before it merges (dependency bumps merge on green checks): the reviewer tries to break the change, and attacks each new guard in both directions, with a broken input that should fail and an honest change that should pass. A guard's docstring, its specification rule, and its changelog line must each be exactly true of what it checks.
- After the merge the branch is deleted.

## Issues

Use the bug or feature template when you open an issue. A bug report is most useful with the version the sign-in page shows (or `make version` in your checkout), the exact steps, and the exact error text.
