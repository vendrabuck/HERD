"""Pins for the Makefile's stack-lifecycle recipes (2026-09-10 gate incident).

A compose service behind a profile that is not enabled is neither an active
service nor an orphan, so a plain ``docker compose down`` (even with
``--remove-orphans``) leaves it running. The e2e Selenium container left behind
by the dev project then holds host port 4444 and the gate's e2e phase fails at
Selenium recreate before any test runs. Every ``down`` must therefore enable the
e2e profile, and the e2e recreate must wait for the Grid healthcheck so the
first Playwright page load does not race the new container's network setup.

A test lab start that fails must print the lab's own container log (the
2026-12-03 nightly showed only `container ldap-test exited (1)`). The scan
joins the Makefile's physical lines at each trailing backslash, as make does,
and reads the logical lines. Every recipe line that runs `$(LDAP_COMPOSE)`,
`$(OIDC_COMPOSE)`, or `$(NOS_COMPOSE)` followed by an `up` word must, on that
same command, carry the `--wait` flag and the one accepted failure branch,
`|| { $(call lab_start_failed,<lab>,$(<LAB>_COMPOSE)); exit 1; }`, where
`<LAB>_COMPOSE` is the variable that ran the `up` and a single
`$(<LAB>_COMPOSE) down ...;` may come before `exit 1`. A recipe line whose
prefix holds `-` (make ignores the error) is refused, and so is such an `up`
on any logical line that is neither a recipe line nor a comment (a variable
that holds the start, for example). The `lab_start_failed` definition is pinned
character for character, and each of the three labs must have at least one
start, so the check does not pass vacuously after a rename.

Limits: a lab started without one of those three variables (the compose
command written out, or an alias variable that holds only `$(LDAP_COMPOSE)`)
is not seen; `--wait-timeout` alone does not count as `--wait`; a `.IGNORE`
target, `make -i`, and the workflows and scripts outside the Makefile are not
read; a start inside a tab-indented `define` body is read as a recipe line, so
its call site's `-` prefix is not seen; makefiles pulled in by `include` are
not read; a recipe line written as a comment (`\t# ...`) is scanned like any other
recipe line.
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


# A test lab's compose command and the `up` word it runs (not `ldap-up` or
# `--up`): the standalone `ldap-up`, `oidc-up`, and `nos-up` recipes and the gate
# phases that inline the same command.
LAB_UP = re.compile(
    r"\$\((?P<var>LDAP_COMPOSE|OIDC_COMPOSE|NOS_COMPOSE)\)[^;|&]*?(?<![\w-])up(?![\w-])"
)
# What must follow that `up`, with nothing but its own flags in between, `--wait`
# among them: the one accepted failure branch. Without the `exit 1` the branch
# would end on the log command's own status, 0, and a failed start would read as
# a success; with anything else in the body (`exit 0; exit 1`, `true || exit 1`)
# the exit can be skipped.
LAB_UP_FAILURE_BRANCH = re.compile(
    r"^(?=[^;|&]*\s--wait(?![\w-]))[^;|&]*\|\| \{ \$\(call lab_start_failed,[^,()]+,"
    r"\$\((?P<var>\w+)\)\); (?:\$\((?P=var)\) down[^;|&{}]*; )?exit 1; \}"
)
ACCEPTED_FORM = (
    "$(<LAB>_COMPOSE) up ... --wait ... || { $(call lab_start_failed,<lab>,$(<LAB>_COMPOSE));"
    " exit 1; } (a `$(<LAB>_COMPOSE) down ...; ` may come before `exit 1`), in a recipe line"
    " with no `-` prefix"
)
LAB_START_FAILED = (
    'lab_start_failed = echo "$(1) did not start; its container log follows:";'
    " $(2) logs --no-color --timestamps"
)
RECIPE_PREFIX = re.compile(r"\t[@+\-\s]*")


def logical_lines(text: str) -> list[str]:
    """The Makefile's lines with each trailing backslash joined to the next line."""
    joined, current = [], None
    for line in text.splitlines():
        current = line if current is None else current[:-1].rstrip() + " " + line.lstrip()
        if not current.endswith("\\"):
            joined.append(current)
            current = None
    if current is not None:
        joined.append(current)
    return joined


def lab_start_problems(text: str) -> list[str]:
    """Why each lab `up` in the Makefile `text` would fail without printing the lab's log."""
    problems = []
    for line in logical_lines(text):
        starts = list(LAB_UP.finditer(line))
        if not starts or (line.lstrip().startswith("#") and not line.startswith("\t")):
            continue
        if not line.startswith("\t"):
            problems.append(f"lab up outside a recipe line; write it as {ACCEPTED_FORM}:\n{line}")
            continue
        if "-" in RECIPE_PREFIX.match(line).group():
            problems.append(f"lab up in a recipe line with a `-` prefix:\n{line}")
        for start in starts:
            branch = LAB_UP_FAILURE_BRANCH.match(line[start.end() :])
            if branch is None:
                problems.append(f"$({start['var']}) up is not written as {ACCEPTED_FORM}:\n{line}")
            elif branch["var"] != start["var"]:
                problems.append(
                    f"$({start['var']}) up prints the log of $({branch['var']}):\n{line}"
                )
    return problems


def test_every_lab_start_prints_the_lab_log_when_it_fails():
    # The 2026-12-03 nightly: `make ldap-up` failed with only `container ldap-test
    # exited (1)`, and the reason, in the container's own log, was printed nowhere.
    lines = [line for line in logical_lines(MAKEFILE.read_text()) if line.startswith("\t")]
    seen = {m["var"] for line in lines for m in LAB_UP.finditer(line)}
    assert seen == {"LDAP_COMPOSE", "OIDC_COMPOSE", "NOS_COMPOSE"}, (
        f"lab up lines found for {sorted(seen)}; the pattern is stale"
    )
    problems = lab_start_problems(MAKEFILE.read_text())
    assert not problems, "\n".join(problems)


def test_lab_start_failed_definition_is_pinned():
    definitions = [
        line
        for line in logical_lines(MAKEFILE.read_text())
        if re.match(r"lab_start_failed\s*[:+?!]?=", line)
    ]
    assert definitions == [LAB_START_FAILED], definitions


_LDAP_LOG = "$(call lab_start_failed,LDAP test server,$(LDAP_COMPOSE));"
_OIDC_LOG = "$(call lab_start_failed,OIDC test provider,$(OIDC_COMPOSE));"
_NOS_LOG = "$(call lab_start_failed,NOS test lab,$(NOS_COMPOSE));"


@pytest.mark.parametrize(
    "text",
    [
        # The pre-fix standalone and gate forms, and the pre-fix nos-up.
        "x:\n\tA=1 $(LDAP_COMPOSE) up -d --wait\n",
        "x:\n\t@a=0; \\\n\t\t$(LDAP_COMPOSE) up -d --wait; \\\n\t\ta=1\n",
        "x:\n\tA=1 B=2 \\\n\t\t$(NOS_COMPOSE) up -d --build --wait\n",
        # A branch that prints but ends on the log command's 0 status, or can skip the exit.
        f"x:\n\t$(OIDC_COMPOSE) up -d --wait || {{ {_OIDC_LOG} }}\n",
        f"x:\n\t$(OIDC_COMPOSE) up -d --wait || {_OIDC_LOG.rstrip(';')}\n",
        f"x:\n\t$(OIDC_COMPOSE) up -d --wait || {{ {_OIDC_LOG} true || exit 1; }}\n",
        f"x:\n\t$(OIDC_COMPOSE) up -d --wait || {{ {_OIDC_LOG} exit 0; exit 1; }}\n",
        "x:\n\t$(LDAP_COMPOSE) up -d --wait || true\n",
        # The other lab's log.
        f"x:\n\t$(LDAP_COMPOSE) up -d --wait || {{ {_OIDC_LOG} exit 1; }}\n",
        # A branch that is not attached to the `up` itself.
        f"x:\n\t$(LDAP_COMPOSE) up -d --wait; true || {{ {_LDAP_LOG} exit 1; }}\n",
        # make ignores the recipe line's error.
        f"x:\n\t-$(LDAP_COMPOSE) up -d --wait || {{ {_LDAP_LOG} exit 1; }}\n",
        f"x:\n\t@-$(LDAP_COMPOSE) up -d --wait || {{ {_LDAP_LOG} exit 1; }}\n",
        # No `--wait`: a container that exits is never seen.
        f"x:\n\t$(LDAP_COMPOSE) up -d || {{ {_LDAP_LOG} exit 1; }}\n",
        f"x:\n\t$(LDAP_COMPOSE) up -d --wait-timeout 120 || {{ {_LDAP_LOG} exit 1; }}\n",
        # The compose command and the `up` split across a continuation.
        "x:\n\t$(LDAP_COMPOSE) \\\n\t\tup -d --wait\n",
        # The start held in a variable.
        f"LDAP_UP_CMD = $(LDAP_COMPOSE) up -d --wait || {{ {_LDAP_LOG} exit 1; }}\n"
        "x:\n\t$(LDAP_UP_CMD)\n",
    ],
)
def test_lab_start_check_refuses(text):
    assert lab_start_problems(text), text


@pytest.mark.parametrize(
    "text",
    [
        f"x:\n\tA=1 $(LDAP_COMPOSE) up -d --wait || {{ {_LDAP_LOG} exit 1; }}\n",
        # The gate form: a variable prefix, a teardown in the branch, a continued line.
        f"x:\n\t@a=0; \\\n\t\tX=1 $(OIDC_COMPOSE) up -d --wait || {{ {_OIDC_LOG}"
        " $(OIDC_COMPOSE) down -v --remove-orphans; exit 1; }; \\\n\t\ta=1\n",
        # nos-up: the variables on one line, the start on the continuation.
        f"x:\n\tA=1 B=2 \\\n\t\t$(NOS_COMPOSE) up -d --build --wait || {{ {_NOS_LOG} exit 1; }}\n",
        # An honest wrap before the branch, and a wait timeout beside --wait.
        f"x:\n\t$(OIDC_COMPOSE) up -d --wait \\\n\t\t|| {{ {_OIDC_LOG} exit 1; }}\n",
        f"x:\n\t$(LDAP_COMPOSE) up -d --wait --wait-timeout 120 || {{ {_LDAP_LOG} exit 1; }}\n",
        # A comment that names a target such as ldap-up is not a start.
        "# $(LDAP_COMPOSE) commands ldap-up/ldap-down wrap\n",
    ],
)
def test_lab_start_check_accepts(text):
    assert lab_start_problems(text) == [], text
