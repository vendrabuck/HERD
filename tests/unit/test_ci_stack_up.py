"""Pins for the CI stack start (issue #2039).

On GitHub's hosted runners some VMs run a process of the runner's own,
`outbound-proxy`, listening on 127.0.0.2:443 for the whole job. Docker cannot bind
0.0.0.0:443 beside it, so the required `integration` job and the nightly failed at
"Start stack" on those VMs, before any test ran, and passed on a rerun that landed
on another VM. The fix, pinned here without a stack and without a Docker daemon:

- ci.yml's `integration` job and nightly.yml's `full-stack` job set
  HERD_GATEWAY_HTTP_PORT and HERD_GATEWAY_HTTPS_PORT in their job `env` to the
  same two ports, 10080 and 10443 (the ports STACK_PORT_BASE=10000 gives an extra
  stack); no step and no other job of either workflow sets them; the OIDC lab
  registers the callback at https://localhost:10443;
- both jobs start the stack with exactly one step whose whole `run` is
  `make _ci-stack-up`, and no step of either job runs `docker compose ... up`
  against the stack's own compose files;
- no step of either job names `https://localhost` (the default ports' address),
  and the nightly's two steps that run pytest against the stack without make take
  the address from `make -s gateway-url`;
- the Makefile's `_ci-stack-up` hands scripts/ci_stack_up.sh the gateway ports it
  derives from the environment or `.env` (80 and 443 when neither sets them),
  proven through real `make` in a scratch copy with stub `docker` and `ss`;
- scripts/ci_stack_up.sh lists the listeners on both gateway ports, runs
  `docker compose up -d`, and runs it again (bounded, with the holder listed each
  time) only when compose's output says one of THIS stack's two gateway host
  ports could not be bound because the address is in use; any other failure, a
  bind failure on another port included, exits at once with compose's own status.
  Exercised against stubs on PATH, DOCKER_HOST on a dead socket.

Limits: the workflow scan reads each step's `run` as text; a stack started from a
script or another make target the step calls is not seen. The script is judged
on the output wording Docker 29 prints for a held port ("failed to bind host port
<address>:<port>/tcp: address already in use"); a Docker that words it
differently gets no retry and fails as before.
"""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "ci_stack_up.sh"
MAKEFILE = REPO_ROOT / "Makefile"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
DEX_CONFIG = REPO_ROOT / "infra" / "oidc-test" / "dex.yaml"
STACK_JOBS = {"ci.yml": "integration", "nightly.yml": "full-stack"}
CI_PORTS = {"HERD_GATEWAY_HTTP_PORT": "10080", "HERD_GATEWAY_HTTPS_PORT": "10443"}
DEAD_DOCKER_HOST = "unix:///nonexistent/herd-test-no-daemon.sock"
HAS_MAKE = shutil.which("make") is not None
SS_LINE = 'LISTEN 0 4096 127.0.0.2:10443 0.0.0.0:* users:(("outbound-proxy",pid=2195,fd=4))'


def _bind_error(address: str) -> str:
    return (
        "Error response from daemon: failed to set up container networking: driver failed "
        "programming external connectivity on endpoint herd-traefik-1 (0123abcd): "
        f"failed to bind host port {address}/tcp: address already in use"
    )


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def _stubs(tmp_path: Path, outcomes: list[tuple[int, str]], ss_output: str = SS_LINE) -> dict:
    """Stub `docker`, `ss`, and `sudo` on PATH. The n-th `docker` call prints the
    n-th outcome's text on stderr, where compose prints the daemon's bind error, and
    exits with its status (the last one repeats); every call of each stub is appended
    to its own log."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    for index, (status, text) in enumerate(outcomes):
        (state / f"out{index}").write_text(text + "\n" if text else "")
        (state / f"rc{index}").write_text(str(status))
    last = len(outcomes) - 1
    _stub(
        bin_dir / "docker",
        f"""echo "$*" >> "{state}/docker.calls"
n=$(wc -l < "{state}/docker.calls")
i=$((n - 1))
[ "$i" -gt {last} ] && i={last}
cat "{state}/out$i" >&2
exit "$(cat "{state}/rc$i")"
""",
    )
    (state / "ss.out").write_text(ss_output + "\n" if ss_output else "")
    _stub(bin_dir / "ss", f'echo "$*" >> "{state}/ss.calls"\ncat "{state}/ss.out"\n')
    _stub(
        bin_dir / "sudo",
        f'echo "$*" >> "{state}/sudo.calls"\n[ "$1" = -n ] && shift\nexec "$@"\n',
    )
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "DOCKER_HOST": DEAD_DOCKER_HOST,
        "HERD_CI_STACK_UP_DELAY": "0",
        **CI_PORTS,
    }
    return {"env": env, "state": state}


def _calls(stubs: dict, name: str) -> list[str]:
    log = stubs["state"] / f"{name}.calls"
    return log.read_text().splitlines() if log.exists() else []


def _run(stubs: dict, **extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", str(SCRIPT)],
        env={**stubs["env"], **extra},
        capture_output=True,
        text=True,
        timeout=60,
    )


# -- the script -----------------------------------------------------------------


def test_free_ports_start_the_stack_once_and_list_the_listeners_first(tmp_path):
    stubs = _stubs(tmp_path, [(0, "Container herd-traefik-1 Started")], ss_output="")
    result = _run(stubs)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "Listeners on gateway host ports 10080 and 10443 before the stack starts:",
        "(none)",
        "Container herd-traefik-1 Started",
    ]
    assert result.stderr == ""
    assert _calls(stubs, "docker") == ["compose up -d"]
    assert _calls(stubs, "ss") == ["-Hltnp ( sport = :10080 or sport = :10443 )"]


def test_a_port_held_then_released_is_named_and_the_start_runs_again(tmp_path):
    stubs = _stubs(tmp_path, [(1, _bind_error("0.0.0.0:10443")), (0, "started")])
    result = _run(stubs)
    assert result.returncode == 0, result.stderr
    assert _calls(stubs, "docker") == ["compose up -d", "compose up -d"]
    assert result.stderr.splitlines() == [
        "Docker could not bind gateway host port 10443: something this job did not "
        "start holds it. Listeners on it now:",
        SS_LINE,
        "Running docker compose up -d again in 0s (attempt 2 of 3).",
    ]
    assert _calls(stubs, "ss")[1:] == ["-Hltnp ( sport = :10443 )"]
    assert result.stdout.splitlines()[-1] == "started"


def test_a_port_held_forever_fails_after_the_last_attempt_with_composes_status(tmp_path):
    stubs = _stubs(tmp_path, [(17, _bind_error("[::]:10080"))])
    result = _run(stubs)
    assert result.returncode == 17
    assert _calls(stubs, "docker") == ["compose up -d"] * 3
    named = (
        "Docker could not bind gateway host port 10080: something this job did not "
        "start holds it. Listeners on it now:"
    )
    assert result.stderr.splitlines().count(named) == 3
    assert result.stderr.splitlines().count(SS_LINE) == 3
    assert result.stderr.splitlines()[-1] == (
        "Gave up after 3 attempt(s): gateway host port 10080 stayed in use."
    )


def test_the_attempt_count_is_a_setting(tmp_path):
    stubs = _stubs(tmp_path, [(1, _bind_error("0.0.0.0:10443"))])
    result = _run(stubs, HERD_CI_STACK_UP_ATTEMPTS="1")
    assert result.returncode == 1
    assert _calls(stubs, "docker") == ["compose up -d"]
    assert result.stderr.splitlines()[-1] == (
        "Gave up after 1 attempt(s): gateway host port 10443 stayed in use."
    )


@pytest.mark.parametrize(
    "output",
    [
        "dependency failed to start: container herd-auth-1 is unhealthy",
        _bind_error("127.0.0.1:5433"),
        _bind_error("0.0.0.0:443"),
        _bind_error("0.0.0.0:110443"),
        "failed to bind host port 0.0.0.0:10443/tcp: permission denied",
        "Bind for 0.0.0.0:10443 failed: port is already allocated",
        "",
    ],
    ids=[
        "unhealthy-service",
        "another-host-port",
        "the-default-port-not-this-stacks",
        "a-longer-port-number",
        "another-bind-error",
        "a-container-holds-it",
        "no-output",
    ],
)
def test_any_other_failure_is_not_retried_and_keeps_composes_status(tmp_path, output):
    stubs = _stubs(tmp_path, [(3, output), (0, "would start")])
    result = _run(stubs)
    assert result.returncode == 3
    assert _calls(stubs, "docker") == ["compose up -d"]
    assert result.stderr.splitlines() == [
        "docker compose up -d failed (exit 3), not on a held gateway port: not retried."
    ]
    assert len(_calls(stubs, "ss")) == 1


def test_the_default_ports_are_80_and_443(tmp_path):
    stubs = _stubs(tmp_path, [(1, _bind_error("0.0.0.0:443")), (0, "")])
    env = {k: v for k, v in stubs["env"].items() if k not in CI_PORTS}
    result = subprocess.run(
        ["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == (
        "Listeners on gateway host ports 80 and 443 before the stack starts:"
    )
    assert "Docker could not bind gateway host port 443:" in result.stderr


def test_on_ci_the_listeners_are_listed_through_sudo(tmp_path):
    stubs = _stubs(tmp_path, [(1, _bind_error("0.0.0.0:10443")), (0, "")])
    result = _run(stubs, CI="true")
    assert result.returncode == 0, result.stderr
    assert _calls(stubs, "sudo") == [
        "-n ss -Hltnp ( sport = :10080 or sport = :10443 )",
        "-n ss -Hltnp ( sport = :10443 )",
    ]


@pytest.mark.parametrize("ci", [None, "1", "false"])
def test_off_ci_sudo_is_never_called(tmp_path, ci):
    stubs = _stubs(tmp_path, [(1, _bind_error("0.0.0.0:10443")), (0, "")])
    result = _run(stubs, **({} if ci is None else {"CI": ci}))
    assert result.returncode == 0, result.stderr
    assert _calls(stubs, "sudo") == []
    assert len(_calls(stubs, "ss")) == 2


def test_a_listing_that_fails_is_reported_and_the_start_goes_on(tmp_path):
    stubs = _stubs(tmp_path, [(0, "")])
    _stub(Path(stubs["env"]["PATH"].split(":")[0]) / "ss", "echo 'ss: no netlink' >&2\nexit 1\n")
    result = _run(stubs)
    assert result.returncode == 0
    assert result.stdout.splitlines()[1] == "(ss could not list them: ss: no netlink)"


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("HERD_GATEWAY_HTTPS_PORT", "0", "Not a host port number: '0'"),
        ("HERD_GATEWAY_HTTPS_PORT", "65536", "Not a host port number: '65536'"),
        ("HERD_GATEWAY_HTTP_PORT", "8o", "Not a host port number: '8o'"),
        ("HERD_GATEWAY_HTTP_PORT", "080", "Not a host port number: '080'"),
        ("HERD_CI_STACK_UP_ATTEMPTS", "0", "must be a whole number from 1, not '0'"),
        ("HERD_CI_STACK_UP_ATTEMPTS", "two", "must be a whole number from 1, not 'two'"),
        ("HERD_CI_STACK_UP_DELAY", "1.5", "must be a whole number of seconds, not '1.5'"),
    ],
)
def test_a_setting_out_of_range_stops_before_compose(tmp_path, name, value, message):
    stubs = _stubs(tmp_path, [(0, "")])
    result = _run(stubs, **{name: value})
    assert result.returncode == 2
    assert message in result.stderr
    assert _calls(stubs, "docker") == []


# -- through real make ------------------------------------------------------------


def _checkout(tmp_path: Path, dotenv: str | None = None) -> Path:
    root = tmp_path / "herd"
    (root / "scripts").mkdir(parents=True)
    shutil.copy2(MAKEFILE, root / "Makefile")
    shutil.copy2(SCRIPT, root / "scripts" / SCRIPT.name)
    if dotenv is not None:
        (root / ".env").write_text(dotenv)
    return root


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
@pytest.mark.parametrize(
    ("env_ports", "dotenv", "expected"),
    [
        (CI_PORTS, None, "10080 and 10443"),
        ({}, "HERD_GATEWAY_HTTP_PORT=10080\nHERD_GATEWAY_HTTPS_PORT=10443\n", "10080 and 10443"),
        ({}, None, "80 and 443"),
    ],
    ids=["job-env", "dotenv", "defaults"],
)
def test_the_make_target_passes_the_derived_ports(tmp_path, env_ports, dotenv, expected):
    root = _checkout(tmp_path, dotenv)
    stubs = _stubs(tmp_path, [(0, "")])
    env = {k: v for k, v in stubs["env"].items() if k not in CI_PORTS}
    result = subprocess.run(
        ["make", "-s", "-C", str(root), "_ci-stack-up"],
        env={**env, **env_ports, "HERD_BUILD": "test", "HERD_BUILD_DATE": ""},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == (
        f"Listeners on gateway host ports {expected} before the stack starts:"
    )
    assert _calls(stubs, "docker") == ["compose up -d"]


@pytest.mark.skipif(not HAS_MAKE, reason="make is not installed")
def test_the_make_target_fails_with_the_scripts_failure(tmp_path):
    root = _checkout(tmp_path)
    stubs = _stubs(tmp_path, [(1, "container herd-auth-1 is unhealthy")])
    result = subprocess.run(
        ["make", "-s", "-C", str(root), "_ci-stack-up"],
        env={**stubs["env"], "HERD_BUILD": "test", "HERD_BUILD_DATE": ""},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert "not on a held gateway port: not retried." in result.stderr


# -- the workflows ------------------------------------------------------------------


def _jobs() -> dict[tuple[str, str], dict]:
    return {
        (name, job): yaml.safe_load((WORKFLOWS / name).read_text())["jobs"][job]
        for name, job in STACK_JOBS.items()
    }


def _starts_the_stack_by_hand(run: str) -> bool:
    for line in run.replace("\\\n", " ").splitlines():
        words = line.split()
        if words[:2] == ["docker", "compose"] and "up" in words:
            if not any(w.startswith(("infra/", "./infra/")) for w in words):
                return True
    return False


def workflow_problems(jobs: dict[tuple[str, str], dict]) -> list[str]:
    problems = []
    for (name, job_name), job in sorted(jobs.items()):
        where = f"{name} job {job_name}"
        env = job.get("env") or {}
        for key, value in CI_PORTS.items():
            if str(env.get(key)) != value:
                problems.append(f"{where} sets {key} to {env.get(key)!r}, not {value}")
        steps = job.get("steps") or []
        starts = [s for s in steps if str(s.get("run", "")).strip() == "make _ci-stack-up"]
        if len(starts) != 1:
            problems.append(f"{where} has {len(starts)} `make _ci-stack-up` steps, not 1")
        for step in steps:
            label = f"{where} step {step.get('name')!r}"
            run = str(step.get("run") or "")
            if any(key in (step.get("env") or {}) or key in run for key in CI_PORTS):
                problems.append(f"{label} sets a gateway port")
            if _starts_the_stack_by_hand(run):
                problems.append(f"{label} starts the stack without make _ci-stack-up")
            if "https://localhost" in run or any(
                "https://localhost" in str(v) for v in (step.get("env") or {}).values()
            ):
                problems.append(f"{label} names https://localhost")
            if "pytest" in run and ("tests/integration" in run or "tests/e2e" in run):
                if "$(make -s gateway-url)" not in run:
                    problems.append(f"{label} runs pytest on the stack without its address")
    return problems


def test_both_stack_jobs_publish_the_gateway_on_the_ci_ports_and_start_it_one_way():
    assert workflow_problems(_jobs()) == []


def test_no_other_job_sets_the_gateway_ports():
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        data = yaml.safe_load(path.read_text()) or {}
        assert not set(CI_PORTS) & set(data.get("env") or {}), path.name
        for job_name, job in (data.get("jobs") or {}).items():
            if STACK_JOBS.get(path.name) == job_name:
                continue
            assert not set(CI_PORTS) & set(job.get("env") or {}), f"{path.name} {job_name}"
            for step in job.get("steps") or []:
                run = str(step.get("run") or "")
                label = f"{path.name} {job_name} {step.get('name')}"
                assert "_ci-stack-up" not in run, label
                assert not any(k in (step.get("env") or {}) or k in run for k in CI_PORTS), label


def test_the_oidc_lab_registers_the_ci_callback():
    port = CI_PORTS["HERD_GATEWAY_HTTPS_PORT"]
    assert f"- https://localhost:{port}/api/auth/oidc/callback" in DEX_CONFIG.read_text()


def _mutated(mutate) -> dict:
    jobs = _jobs()
    mutate(jobs)
    return jobs


def _step(jobs, name, title):
    job = jobs[(name, STACK_JOBS[name])]
    return next(s for s in job["steps"] if s.get("name") == title)


@pytest.mark.parametrize(
    ("mutate", "problem"),
    [
        (
            lambda j: j[("ci.yml", "integration")]["env"].pop("HERD_GATEWAY_HTTPS_PORT"),
            "ci.yml job integration sets HERD_GATEWAY_HTTPS_PORT to None, not 10443",
        ),
        (
            lambda j: j[("nightly.yml", "full-stack")]["env"].update(HERD_GATEWAY_HTTP_PORT="80"),
            "nightly.yml job full-stack sets HERD_GATEWAY_HTTP_PORT to '80', not 10080",
        ),
        (
            lambda j: _step(j, "ci.yml", "Start stack").update(run="docker compose up -d"),
            "ci.yml job integration has 0 `make _ci-stack-up` steps, not 1",
        ),
        (
            lambda j: _step(j, "nightly.yml", "Start stack").update(
                run="make _ci-stack-up || docker compose up -d"
            ),
            "nightly.yml job full-stack has 0 `make _ci-stack-up` steps, not 1",
        ),
        (
            lambda j: _step(j, "nightly.yml", "Build images").update(
                run="docker compose build\ndocker compose up -d"
            ),
            "nightly.yml job full-stack step 'Build images' starts the stack without "
            "make _ci-stack-up",
        ),
        (
            lambda j: _step(j, "nightly.yml", "Load test (locust, headless)").update(
                run="HERD_BASE_URL=https://localhost make test-load"
            ),
            "nightly.yml job full-stack step 'Load test (locust, headless)' names https://localhost",
        ),
        (
            lambda j: _step(j, "nightly.yml", "Integration tests (full failure set)").update(
                run='uv run pytest tests/integration/ -v -m "not ai_model"'
            ),
            "nightly.yml job full-stack step 'Integration tests (full failure set)' runs "
            "pytest on the stack without its address",
        ),
        (
            lambda j: (
                _step(j, "ci.yml", "Smoke pass (Playwright, every routed page)")
                .setdefault("env", {})
                .update(HERD_GATEWAY_HTTPS_PORT="443")
            ),
            "ci.yml job integration step 'Smoke pass (Playwright, every routed page)' sets "
            "a gateway port",
        ),
    ],
    ids=[
        "ci-port-missing",
        "nightly-default-port",
        "ci-bare-compose-up",
        "nightly-compose-fallback",
        "a-second-start",
        "hard-coded-address",
        "pytest-without-the-address",
        "step-env-port",
    ],
)
def test_the_workflow_scan_refuses_a_broken_workflow(mutate, problem):
    assert problem in workflow_problems(_mutated(mutate))


def test_the_workflow_scan_ignores_a_lab_compose_up():
    def mutate(jobs):
        _step(jobs, "nightly.yml", "Build images").update(
            run="docker compose -p herd-nos-test -f infra/nos-test/docker-compose.yml up -d"
        )

    assert workflow_problems(_mutated(mutate)) == []
