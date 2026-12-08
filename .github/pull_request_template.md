## What and why

_What this changes and why. Link the issue: "Closes #NNNN" or "Refs #NNNN"._

## Checklist

- [ ] Tests land with the code, at the level the change touches (see CONTRIBUTING.md).
- [ ] A fixed test carries a mutation proof: the test, the mutation, and the failure it printed.
- [ ] A changelog fragment under `changelog.d/` (`<number>-<slug>.md`, one `- <Kind>: <text>` line per entry).
- [ ] A behavior change updates its area's specification under `docs/specs/`, with "Enforced in" and "Pinned by" lines.
- [ ] A new setting has its Settings field, its `docker-compose.yml` line, and a `docs/ENV_VARS.md` row.
- [ ] `make lint` is clean and `ruff format --check .` passes.

## Verification

_What you ran and what it printed. Name each command and its result, for example "make test-reservations: N passed, 0 failed". For a fixed test, give the mutation and the failure line. Say plainly what you did not run and why (no stack, a lab not up)._

- Commands run and their results:
- Mutation proof (test, mutation, observed failure):
- Not run, and why:
