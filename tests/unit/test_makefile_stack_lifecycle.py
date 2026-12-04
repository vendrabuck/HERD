"""Pins for the Makefile's stack-lifecycle recipes (2026-09-10 gate incident).

A compose service behind a profile that is not enabled is neither an active
service nor an orphan, so a plain ``docker compose down`` (even with
``--remove-orphans``) leaves it running. The e2e Selenium container left behind
by the dev project then holds host port 4444 and the gate's e2e phase fails at
Selenium recreate before any test runs. Every ``down`` must therefore enable the
e2e profile, and the e2e recreate must wait for the Grid healthcheck so the
first Playwright page load does not race the new container's network setup.

A test lab start that fails must print the lab's own container log (the
2026-12-03 nightly showed only `container ldap-test exited (1)`). Every recipe
line that runs `$(LDAP_COMPOSE) ... up` or `$(OIDC_COMPOSE) ... up` must attach,
to that same command with only its flags in between, an `|| { ... }` branch that
calls `lab_start_failed` with the same compose variable and ends in `exit 1`.
Limits: the scan reads one physical line at a time, so a start whose `||`
branch sits on a continued line is refused, and a lab started through any other
spelling than those two variables is not seen; at least one start of each lab
must be found, so the check does not pass vacuously after a rename.
"""

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
MAKEFILE = REPO_ROOT / "Makefile"
DEV_OVERRIDE = REPO_ROOT / "docker-compose.override.yml"

# A recipe line invoking `docker compose [flags] down` or `$(GATE_COMPOSE) [flags] down`,
# anywhere in the line (issue #783): a leading `@`/`-`, a `VAR=value` prefix, or the
# whole call sitting inside an `if ...; then ... ; fi` all escaped the earlier anchored
# form. `flags` captures whatever sits between the compose invocation and `down`.
DOWN_LINE = re.compile(r"^\t.*?(?:docker compose|\$\(GATE_COMPOSE\))(?P<flags>.*?)\bdown\b")


def _recipe_lines() -> list[str]:
    return [line for line in MAKEFILE.read_text().splitlines() if line.startswith("\t")]


def test_every_compose_down_enables_the_e2e_profile():
    downs = [line for line in _recipe_lines() if DOWN_LINE.match(line)]
    assert downs, "no compose down recipe lines found; the pattern is stale"
    missing = [line for line in downs if "--profile e2e" not in DOWN_LINE.match(line)["flags"]]
    assert not missing, "compose down without --profile e2e:\n" + "\n".join(missing)


def test_ldap_compose_down_is_not_in_scope():
    # LDAP_COMPOSE targets its own single-service file with no profiles; the pin
    # above must not silently start matching it if that variable is ever renamed.
    assert not any("$(LDAP_COMPOSE)" in line and DOWN_LINE.match(line) for line in _recipe_lines())


def test_nos_compose_down_is_not_in_scope():
    # NOS_COMPOSE targets its own single-service-project lab file with no
    # profiles either; same reasoning and same pin as LDAP_COMPOSE above.
    assert not any("$(NOS_COMPOSE)" in line and DOWN_LINE.match(line) for line in _recipe_lines())


def test_down_line_matches_previously_escaping_spellings():
    # Probed against the pre-#783 regex (`^\t-?\s*(?:docker compose|...)`), these
    # three all escaped it: a leading `@`, a `VAR=value` prefix before the compose
    # invocation, and the invocation sitting inside an `if ...; then ...; fi` guard.
    escaping_spellings = [
        "\t@docker compose down -v",
        "\tCOMPOSE_PROJECT_NAME=x docker compose down",
        '\t@if [ -n "$$x" ]; then docker compose down; fi',
    ]
    for line in escaping_spellings:
        assert DOWN_LINE.match(line), f"tightened DOWN_LINE should match: {line!r}"


def test_e2e_selenium_recreate_waits_for_health():
    recreates = [
        line
        for line in _recipe_lines()
        if "--profile e2e up" in line and "selenium" in line and "--force-recreate" in line
    ]
    assert len(recreates) == 1, recreates
    assert "--wait" in recreates[0]


def test_dev_override_selenium_has_grid_healthcheck():
    data = yaml.safe_load(DEV_OVERRIDE.read_text())
    selenium = data["services"]["selenium"]
    assert "e2e" in selenium.get("profiles", [])
    test = selenium["healthcheck"]["test"]
    assert test[0] == "CMD" and test[1] == "/opt/bin/check-grid.sh", test


def test_stack_wait_initializes_elapsed_before_the_loop():
    text = MAKEFILE.read_text()
    recipe = text[text.index("_master-wait-healthy:") :].split("\n\n", 1)[0]
    assert "START=$$(date +%s); ELAPSED=0;" in recipe


# A test lab's compose command (each pinned to its own project with -p) and the
# `up` it runs, anywhere in a recipe line: the standalone `ldap-up` and `oidc-up`
# recipes and the gate phases that inline the same command.
LAB_UP = re.compile(r"\$\((?P<var>LDAP_COMPOSE|OIDC_COMPOSE)\)[^;|&]*?\bup\b")
# What must follow that `up` with nothing but its own flags in between: an `||`
# branch that calls lab_start_failed for the same compose command and then exits
# non-zero. Without the `exit 1` the branch would end on the log command's own
# status, 0, and a failed start would read as a success.
LAB_UP_FAILURE_BRANCH = re.compile(
    r"^[^;|&]*\|\| \{ \$\(call lab_start_failed,[^,()]+,\$\((?P<var>\w+)\)\);[^{}]*\bexit 1; \}"
)


def lab_start_problems(line: str) -> list[str]:
    """Why each lab `up` in `line` would fail without printing the lab's log."""
    problems = []
    for start in LAB_UP.finditer(line):
        branch = LAB_UP_FAILURE_BRANCH.match(line[start.end() :])
        if branch is None:
            problems.append(
                f"$({start['var']}) up has no `|| {{ $(call lab_start_failed,...); ... exit 1; }}`"
            )
        elif branch["var"] != start["var"]:
            problems.append(f"$({start['var']}) up prints the log of $({branch['var']})")
    return problems


def test_every_lab_start_prints_the_lab_log_when_it_fails():
    # The 2026-12-03 nightly: `make ldap-up` failed with only `container ldap-test
    # exited (1)`, and the reason, in the container's own log, was printed nowhere.
    starts = [line for line in _recipe_lines() if LAB_UP.search(line)]
    seen = {m["var"] for line in starts for m in LAB_UP.finditer(line)}
    assert seen == {"LDAP_COMPOSE", "OIDC_COMPOSE"}, (
        f"lab up lines found for {sorted(seen)}; the pattern is stale"
    )
    problems = [f"{p}:\n{line}" for line in starts for p in lab_start_problems(line)]
    assert not problems, "\n".join(problems)


def test_lab_start_failed_prints_the_compose_log():
    definitions = [
        line for line in MAKEFILE.read_text().splitlines() if line.startswith("lab_start_failed =")
    ]
    assert len(definitions) == 1, definitions
    assert "$(2) logs --no-color" in definitions[0], definitions[0]


_LDAP_UP = "\t$(LDAP_COMPOSE) up -d --wait"
_OIDC_UP = "\t$(OIDC_COMPOSE) up -d --wait"
_LDAP_LOG = "$(call lab_start_failed,LDAP test server,$(LDAP_COMPOSE));"
_OIDC_LOG = "$(call lab_start_failed,OIDC test provider,$(OIDC_COMPOSE));"


@pytest.mark.parametrize(
    "line",
    [
        # The pre-fix standalone and gate forms.
        "\tHERD_TEST_LDAP_PORT=$(HERD_TEST_LDAP_PORT) $(LDAP_COMPOSE) up -d --wait",
        "\t\tHERD_TEST_LDAP_PORT=$(HERD_TEST_LDAP_PORT) $(LDAP_COMPOSE) up -d --wait; \\",
        # A branch that prints but ends on the log command's 0 status.
        f"{_OIDC_UP} || {{ {_OIDC_LOG} }}",
        f"{_OIDC_UP} || {_OIDC_LOG.rstrip(';')}",
        # The other lab's log.
        f"{_LDAP_UP} || {{ {_OIDC_LOG} exit 1; }}",
        # A branch that is not attached to the `up` itself.
        f"{_LDAP_UP}; true || {{ {_LDAP_LOG} exit 1; }}",
        f"{_LDAP_UP} || true",
    ],
)
def test_lab_start_check_refuses(line):
    assert lab_start_problems(line), line


@pytest.mark.parametrize(
    "line",
    [
        f"{_LDAP_UP} || {{ {_LDAP_LOG} exit 1; }}",
        # The gate form: a variable prefix, a teardown in the branch, a continued line.
        f"\tX=1 {_OIDC_UP[1:]} || {{ {_OIDC_LOG} $(OIDC_COMPOSE) down -v; exit 1; }}; \\",
    ],
)
def test_lab_start_check_accepts(line):
    assert lab_start_problems(line) == [], line
