"""Save and Restart's client side (issue #1326, ADR 0017): app.docker_ctl.restart_services.

The config service no longer talks to Docker. These tests run restart_services, and
POST /apply through the app, against a fake restarter: a standard-library HTTP server
on a loopback port that records each request and answers what the test sets. They pin
the one call the service makes (a bare POST /restart), the mapping of every answer to
`{restarted, errors}` with fixed wording, and that the restarter's body is passed
through only when it has exactly that shape.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import json
import logging
import re
import socket
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from app import docker_ctl
from app.docker_ctl import (
    IN_PROGRESS_ERROR,
    RESTART_PATH,
    UNEXPECTED_BODY_ERROR,
    restart_services,
)
from app.main import app
from httpx import ASGITransport, AsyncClient

APP_DIR = Path(docker_ctl.__file__).resolve().parent
GOOD = {"restarted": ["auth", "inventory"], "errors": ["Failed to restart acl: DockerAPIError"]}
LEAK = "secret-daemon-text /var/run/docker.sock"


class FakeRestarter:
    def __init__(self):
        self.status = 200
        self.body: bytes = json.dumps(GOOD).encode()
        self.hang = threading.Event()  # set: answer; clear and `hold`: never answer
        self.hold = False
        self.requests: list[dict] = []
        self.arrived = threading.Event()  # set once a request has been read


@pytest.fixture
def restarter(monkeypatch):
    fake = FakeRestarter()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            fake.requests.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "body": self.rfile.read(length),
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                }
            )
            fake.arrived.set()
            if fake.hold:
                fake.hang.wait(10)
                return
            self.send_response(fake.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(fake.body)))
            self.end_headers()
            self.wfile.write(fake.body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    monkeypatch.setattr(docker_ctl, "RESTARTER_HOST", "127.0.0.1")
    monkeypatch.setattr(docker_ctl, "RESTARTER_PORT", server.server_address[1])
    yield fake
    fake.hang.set()
    server.shutdown()
    server.server_close()


def test_the_one_call_is_a_bare_post_restart(restarter):
    assert restart_services() == GOOD
    assert len(restarter.requests) == 1
    request = restarter.requests[0]
    assert (request["method"], request["path"], request["body"]) == ("POST", "/restart", b"")
    assert RESTART_PATH == "/restart"
    assert request["headers"]["content-length"] == "0"
    assert set(request["headers"]) <= {"host", "accept-encoding", "content-length"}


def test_the_answer_is_passed_through_when_it_has_exactly_the_shape(restarter):
    restarter.body = json.dumps({"restarted": [], "errors": []}).encode()
    assert restart_services() == {"restarted": [], "errors": []}


def test_a_409_is_the_in_progress_entry(restarter):
    restarter.status = 409
    restarter.body = json.dumps({"detail": LEAK}).encode()

    assert restart_services() == {"restarted": [], "errors": ["A restart is already in progress"]}
    assert IN_PROGRESS_ERROR == "A restart is already in progress"


@pytest.mark.parametrize("status", [201, 204, 400, 404, 405, 500, 502])
def test_another_status_is_named_and_the_body_never_echoed(restarter, status, caplog):
    restarter.status = status
    restarter.body = json.dumps({"restarted": ["x"], "errors": [LEAK]}).encode()
    caplog.set_level(logging.ERROR, logger="app.docker_ctl")

    result = restart_services()

    assert result == {"restarted": [], "errors": [f"The restart service answered HTTP {status}"]}
    assert LEAK not in json.dumps(result)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'"text"',
        b"{}",
        json.dumps({"restarted": []}).encode(),
        json.dumps({"restarted": [], "errors": [], "detail": LEAK}).encode(),
        json.dumps({"restarted": "auth", "errors": []}).encode(),
        json.dumps({"restarted": [], "errors": [1]}).encode(),
        json.dumps({"restarted": [], "errors": [None]}).encode(),
        json.dumps({"restarted": [], "errors": [""]}).encode(),
        json.dumps({"restarted": [], "errors": ["x" * 201]}).encode(),
        json.dumps({"restarted": [], "errors": ["line\nbreak"]}).encode(),
        json.dumps({"restarted": ["a"] * 65, "errors": []}).encode(),
        json.dumps({"restarted": [{"name": LEAK}], "errors": []}).encode(),
        b"\xff\xfe",
        b"{" + b" " * (70 * 1024) + b"}",
    ],
    ids=[
        "not-json",
        "list",
        "string",
        "empty-object",
        "missing-key",
        "extra-key",
        "not-a-list",
        "int-entry",
        "null-entry",
        "empty-entry",
        "long-entry",
        "unprintable-entry",
        "too-many",
        "object-entry",
        "not-utf8",
        "oversized",
    ],
)
def test_any_other_200_body_is_the_unexpected_body_entry(restarter, body):
    restarter.body = body

    result = restart_services()

    assert result == {"restarted": [], "errors": [UNEXPECTED_BODY_ERROR]}
    assert UNEXPECTED_BODY_ERROR == "The restart service answered an unexpected body"


# -- A 200 body the parser refuses for its shape, not its syntax (issue #1594) --
#
# `json.loads` raises RecursionError, which is not a ValueError, for a document nested
# past the interpreter's bound. That bound is the interpreter's, not HERD's: about
# 10,000 levels on 3.12 and 3.13 (the config image runs 3.12), about 43,000 on 3.14.0
# and 52,000 on 3.14.3, moving a few levels with the call stack it
# runs on. So no test pins a depth: the bound is measured on the running interpreter,
# in a worker thread as POST /apply runs the call, and the cases are either derived
# from it or are the deepest documents that fit under MAX_RESPONSE_BYTES. A longer body
# is refused by its length before it is parsed, so the deepest body that fits is the
# deepest the parser can ever be handed. On 3.14 no body that fits reaches the bound:
# the deep cases there are refused for their shape or their length, and
# test_a_parser_recursion_error_is_the_unexpected_body_entry pins the catch itself.

_DEPTH_MARGIN = 500
_CAP = docker_ctl.MAX_RESPONSE_BYTES


def _nest(depth: int, inner: str = "") -> str:
    return "[" * depth + inner + "]" * depth


@functools.cache
def _depth_bound_here() -> int:
    """The fewest nested arrays `json.loads` refuses with RecursionError, measured
    in a worker thread (POST /apply runs restart_services in one)."""
    found: dict[str, int] = {}

    def _measure() -> None:
        lo, hi = 1, 200_000
        while lo < hi:
            mid = (lo + hi) // 2
            try:
                json.loads(_nest(mid))
            except RecursionError:
                hi = mid
            else:
                lo = mid + 1
        found["bound"] = lo

    worker = threading.Thread(target=_measure)
    worker.start()
    worker.join()
    return found["bound"]


def _deepest_arrays_that_fit() -> bytes:
    return _nest(_CAP // 2).encode()


def _deepest_objects_that_fit() -> bytes:
    levels = (_CAP - 1) // len('{"a":}')
    return ('{"a":' * levels + "1" + "}" * levels).encode()


def _deep_inside_the_shape() -> bytes:
    head, tail = '{"restarted": ', ', "errors": []}'
    levels = (_CAP - len(head) - len(tail)) // 2
    return (head + _nest(levels) + tail).encode()


def _raise_recursion_error(_body):
    raise RecursionError("maximum recursion depth exceeded")


def test_a_parser_recursion_error_is_the_unexpected_body_entry(monkeypatch):
    """The catch itself, on every interpreter: whatever depth the running parser
    refuses at, a RecursionError out of `json.loads` is the unexpected-body entry.
    Only the module's name is patched, never the shared `json` module."""
    monkeypatch.setattr(docker_ctl, "json", SimpleNamespace(loads=_raise_recursion_error))

    assert docker_ctl._validated(b"[]") is None


def _image_python_minor() -> int:
    """The minor version of the `FROM python:3.<minor>` line the config image runs."""
    dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
    found = re.findall(r"^FROM python:3\.(\d+)", dockerfile.read_text(), re.MULTILINE)
    assert len(found) == 1, f"expected one FROM python:3.<minor> line in {dockerfile}"
    return int(found[0])


def test_the_deep_bodies_are_past_the_parser_bound_here():
    """The precondition of the deep cases, stated so the interpreter the config image
    runs fails here, loudly, if its bound no longer fits under the cap, not by passing
    a case that never reached the depth refusal. On another interpreter whose bound
    does not fit it is a skip: test_a_parser_recursion_error_is_the_unexpected_body_entry
    pins the catch there."""
    bound = _depth_bound_here()
    fits = bound + _DEPTH_MARGIN <= _CAP // 2
    if not fits and sys.version_info[:2] != (3, _image_python_minor()):
        pytest.skip(
            f"json.loads refuses only past {bound} levels on this interpreter; no body "
            f"under {_CAP} bytes reaches the depth refusal, so "
            "test_a_parser_recursion_error_is_the_unexpected_body_entry alone pins the "
            "catch here"
        )
    assert fits, (
        f"json.loads refuses only past {bound} levels here, so no body under "
        f"{_CAP} bytes reaches the depth refusal; the deep cases below no longer "
        "test the RecursionError catch in _validated"
    )
    for body in (_deepest_arrays_that_fit(), _deepest_objects_that_fit()):
        assert len(body) <= _CAP
        with pytest.raises(RecursionError):
            json.loads(body)
    assert len(_deep_inside_the_shape()) <= _CAP
    with pytest.raises(RecursionError):
        json.loads(_deep_inside_the_shape())


_SHAPE_REFUSED_BODIES = {
    "deep-just-past-the-bound": lambda: _nest(_depth_bound_here() + _DEPTH_MARGIN).encode(),
    "deep-arrays-at-the-cap": _deepest_arrays_that_fit,
    "deep-objects-at-the-cap": _deepest_objects_that_fit,
    "deep-inside-the-shape": _deep_inside_the_shape,
    "long-integer": lambda: ("[" + "1" * 4301 + "]").encode(),
    "long-integer-entry": lambda: ('{"restarted": [' + "1" * 4301 + '], "errors": []}').encode(),
    "nan-top-level": lambda: b"NaN",
    "infinity-entry": lambda: b'{"restarted": [Infinity], "errors": []}',
    "lone-surrogate-entry": lambda: b'{"restarted": ["\\ud800"], "errors": []}',
    "null": lambda: b"null",
    "number": lambda: b"1",
    "true": lambda: b"true",
    "empty": lambda: b"",
    "truncated": lambda: json.dumps(GOOD).encode()[:-1],
    "good-shape-one-byte-over-the-cap": lambda: (
        json.dumps(GOOD) + " " * (_CAP + 1 - len(json.dumps(GOOD)))
    ).encode(),
}


@pytest.mark.parametrize("kind", list(_SHAPE_REFUSED_BODIES))
def test_a_body_refused_for_its_shape_is_the_unexpected_body_entry(restarter, kind, caplog):
    body = _SHAPE_REFUSED_BODIES[kind]()
    restarter.body = body
    caplog.set_level(logging.ERROR, logger="app.docker_ctl")

    result = restart_services()

    assert result == {"restarted": [], "errors": [UNEXPECTED_BODY_ERROR]}
    # The body goes to the log, cut at 500 bytes, never to the answer.
    logged = [r for r in caplog.records if r.name == "app.docker_ctl"]
    assert [r.getMessage() for r in logged] == [
        f"The restart service answered an unexpected body: {body[:500]!r}"
    ]


def test_the_largest_body_that_fits_is_still_passed_through(restarter):
    """The cap's other side: the expected shape padded to exactly the cap is read."""
    text = json.dumps(GOOD)
    restarter.body = (text + " " * (_CAP - len(text))).encode()
    assert len(restarter.body) == _CAP

    assert restart_services() == GOOD


def test_a_refused_connection_is_cannot_reach_with_the_class_only(monkeypatch, caplog):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
    monkeypatch.setattr(docker_ctl, "RESTARTER_HOST", "127.0.0.1")
    monkeypatch.setattr(docker_ctl, "RESTARTER_PORT", free_port)
    caplog.set_level(logging.ERROR, logger="app.docker_ctl")

    result = restart_services()

    assert result == {
        "restarted": [],
        "errors": ["Cannot reach the restart service: ConnectionRefusedError"],
    }
    assert "Connection refused" in caplog.text


def test_an_unresolvable_restarter_is_cannot_reach(monkeypatch):
    monkeypatch.setattr(docker_ctl, "RESTARTER_HOST", "restarter.invalid")

    result = restart_services()

    assert result == {"restarted": [], "errors": ["Cannot reach the restart service: gaierror"]}


def test_a_silent_restarter_times_out(restarter, monkeypatch):
    restarter.hold = True
    monkeypatch.setattr(docker_ctl, "RESTART_TIMEOUT_SECONDS", 0.3)

    result = restart_services()

    assert result == {"restarted": [], "errors": ["Cannot reach the restart service: TimeoutError"]}


def test_the_restarter_address_is_the_compose_service_on_herd_ctl():
    assert (docker_ctl.RESTARTER_HOST, docker_ctl.RESTARTER_PORT) == ("restarter", 8000)


# -- Through the API --


@pytest.fixture
def async_client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _configured_session(client) -> dict:
    from app.config_store import CONFIG_FILE

    Path(CONFIG_FILE).write_text("{}")
    login = await client.post("/login", json={"password": "test-config-pass"})
    return {"Authorization": f"Bearer {login.json()['token']}"}


async def test_apply_answers_the_restarters_result(async_client, restarter):
    headers = await _configured_session(async_client)

    response = await async_client.post("/apply", headers=headers)

    assert (response.status_code, response.json()) == (200, GOOD)


@pytest.mark.parametrize(
    "target",
    [
        "/apply?service=postgres",
        "/apply?project=other&t=0",
    ],
)
async def test_apply_passes_nothing_from_the_request_on(async_client, restarter, target):
    headers = await _configured_session(async_client)
    headers["X-Service"] = "postgres"

    response = await async_client.post(
        target, headers=headers, json={"services": ["postgres"], "project": "other"}
    )

    assert (response.status_code, response.json()) == (200, GOOD)
    assert [(r["method"], r["path"], r["body"]) for r in restarter.requests] == [
        ("POST", "/restart", b"")
    ]
    assert "x-service" not in restarter.requests[0]["headers"]
    assert "authorization" not in restarter.requests[0]["headers"]


async def test_apply_passes_the_409_on_as_an_error_entry(async_client, restarter):
    restarter.status = 409
    headers = await _configured_session(async_client)

    response = await async_client.post("/apply", headers=headers)

    assert (response.status_code, response.json()) == (
        200,
        {"restarted": [], "errors": ["A restart is already in progress"]},
    )


async def test_apply_unconfigured_makes_no_call(async_client, restarter):
    login = await async_client.post("/login", json={"password": "test-config-pass"})
    headers = {"Authorization": f"Bearer {login.json()['token']}"}

    response = await async_client.post("/apply", headers=headers)

    assert response.status_code == 400
    assert restarter.requests == []


async def test_apply_without_a_session_makes_no_call(async_client, restarter):
    response = await async_client.post("/apply")

    assert response.status_code == 401
    assert restarter.requests == []


# -- The last restart, read back (issue #1433) --

NO_RUN = {"id": None, "state": "none", "result": None, "finished_at": None}
# The record's clock in these tests (the record itself is pinned in test_restart_record.py).
FINISHED = datetime(2026, 11, 27, 16, 51, 23, tzinfo=timezone.utc)
FINISHED_TEXT = "2026-11-27T16:51:23+00:00"


@pytest.fixture(autouse=True)
def fixed_record_clock(monkeypatch):
    import app.restart_record as restart_record

    monkeypatch.setattr(
        restart_record, "RECORD", restart_record.RestartRecord(clock=lambda: FINISHED)
    )


async def _last(client, headers) -> dict:
    response = await client.get("/apply/last", headers=headers)
    assert response.status_code == 200
    return response.json()


def _is_run_id(value) -> bool:
    return (
        isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)
    )


async def test_last_is_no_run_before_any_restart(async_client, restarter):
    headers = await _configured_session(async_client)

    assert await _last(async_client, headers) == NO_RUN
    assert restarter.requests == []


@pytest.mark.parametrize("auth", [None, "Bearer not-a-token"], ids=["no-session", "bad-token"])
async def test_last_needs_a_session(async_client, restarter, auth):
    headers = await _configured_session(async_client)
    await async_client.post("/apply", headers=headers)
    sent = {} if auth is None else {"Authorization": auth}

    response = await async_client.get("/apply/last", headers=sent)

    assert response.status_code == 401
    assert "restarted" not in response.text


async def test_last_holds_the_finished_result_and_each_run_has_a_new_id(async_client, restarter):
    headers = await _configured_session(async_client)

    first = await async_client.post("/apply", headers=headers)
    last = await _last(async_client, headers)
    assert first.json() == GOOD
    assert (last["state"], last["result"], last["finished_at"]) == ("done", GOOD, FINISHED_TEXT)
    assert _is_run_id(last["id"])

    restarter.body = json.dumps({"restarted": ["auth"], "errors": []}).encode()
    await async_client.post("/apply", headers=headers)
    again = await _last(async_client, headers)
    assert (again["state"], again["result"]) == ("done", {"restarted": ["auth"], "errors": []})
    assert _is_run_id(again["id"]) and again["id"] != last["id"]


async def test_last_records_an_error_result_as_answered(async_client, restarter):
    restarter.status = 500
    headers = await _configured_session(async_client)

    answered = (await async_client.post("/apply", headers=headers)).json()

    assert answered == {"restarted": [], "errors": ["The restart service answered HTTP 500"]}
    assert (await _last(async_client, headers))["result"] == answered


@pytest.mark.parametrize(
    "kind", ["deep-arrays-at-the-cap", "deep-inside-the-shape", "long-integer", "empty"]
)
async def test_apply_answers_and_records_a_shape_refused_body_as_the_unexpected_body_entry(
    async_client, restarter, kind
):
    """Issue #1594: a too-deep body was a 500 and a run recorded as ended without a
    result; every body refused for its shape is the one unexpected-body entry, in the
    answer and in the record alike."""
    restarter.body = _SHAPE_REFUSED_BODIES[kind]()
    headers = await _configured_session(async_client)

    response = await async_client.post("/apply", headers=headers)

    expected = {"restarted": [], "errors": [UNEXPECTED_BODY_ERROR]}
    assert (response.status_code, response.json()) == (200, expected)
    last = await _last(async_client, headers)
    assert (last["state"], last["result"], last["finished_at"]) == (
        "done",
        expected,
        FINISHED_TEXT,
    )


@pytest.mark.parametrize("refusal", ["no-session", "unrotated", "unconfigured"])
async def test_a_refused_apply_leaves_the_record(async_client, restarter, monkeypatch, refusal):
    import app.main as main
    from app.config_store import CONFIG_FILE

    headers = await _configured_session(async_client)
    await async_client.post("/apply", headers=headers)
    before = await _last(async_client, headers)
    sent = dict(headers)
    if refusal == "no-session":
        sent = {}
    elif refusal == "unrotated":
        monkeypatch.setattr(main, "is_password_changed", lambda: False)
    else:
        Path(CONFIG_FILE).unlink()

    refused = await async_client.post("/apply", headers=sent)

    assert (
        refused.status_code == {"no-session": 401, "unrotated": 403, "unconfigured": 400}[refusal]
    )
    assert len(restarter.requests) == 1
    assert await _last(async_client, headers) == before


async def test_last_is_running_during_the_restart_and_a_second_apply_is_refused(
    async_client, restarter
):
    restarter.hold = True
    headers = await _configured_session(async_client)

    pending = asyncio.create_task(async_client.post("/apply", headers=headers))
    assert await asyncio.to_thread(restarter.arrived.wait, 10)
    running = await _last(async_client, headers)
    assert (running["state"], running["result"], running["finished_at"]) == (
        "running",
        None,
        None,
    )
    assert _is_run_id(running["id"])

    # A second click while the first restart runs: the in-progress entry, no second
    # call to the restarter, and the first run's record untouched.
    second = await async_client.post("/apply", headers=headers)
    assert (second.status_code, second.json()) == (
        200,
        {"restarted": [], "errors": [IN_PROGRESS_ERROR]},
    )
    assert len(restarter.requests) == 1
    assert await _last(async_client, headers) == running

    restarter.hang.set()  # the fake restarter hangs up without an answer
    first = (await pending).json()
    assert first == {
        "restarted": [],
        "errors": ["Cannot reach the restart service: RemoteDisconnected"],
    }
    assert await _last(async_client, headers) == {
        "id": running["id"],
        "state": "done",
        "result": first,
        "finished_at": FINISHED_TEXT,
    }


async def test_the_result_is_recorded_when_the_request_is_cut_off(
    async_client, restarter, monkeypatch
):
    """The browser's request dies mid-restart (ERR_NETWORK_CHANGED): the route's await
    is cancelled, the restart goes on, and the worker thread still records its result."""
    import app.restart_record as restart_record

    finished = threading.Event()

    class SignallingRecord(restart_record.RestartRecord):
        def finish(self, run_id, result):
            super().finish(run_id, result)
            finished.set()

    monkeypatch.setattr(restart_record, "RECORD", SignallingRecord(clock=lambda: FINISHED))
    restarter.hold = True
    headers = await _configured_session(async_client)

    pending = asyncio.create_task(async_client.post("/apply", headers=headers))
    assert await asyncio.to_thread(restarter.arrived.wait, 10)
    run_id = (await _last(async_client, headers))["id"]
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert (await _last(async_client, headers))["state"] == "running"

    restarter.hang.set()  # the restart ends after the request is gone
    assert await asyncio.to_thread(finished.wait, 10)
    last = await _last(async_client, headers)
    assert last == {
        "id": run_id,
        "state": "done",
        "result": {
            "restarted": [],
            "errors": ["Cannot reach the restart service: RemoteDisconnected"],
        },
        "finished_at": FINISHED_TEXT,
    }


async def test_a_restart_that_raises_is_recorded_as_lost_and_frees_the_next(
    async_client, restarter, monkeypatch
):
    import app.main as main

    def boom():
        raise RuntimeError("unexpected")

    headers = await _configured_session(async_client)

    with monkeypatch.context() as patched:
        patched.setattr(main, "restart_services", boom)
        with pytest.raises(RuntimeError):
            await async_client.post("/apply", headers=headers)
    lost = await _last(async_client, headers)
    assert (lost["state"], lost["result"], lost["finished_at"]) == (
        "done",
        {"restarted": [], "errors": ["The restart ended without a result; check service health"]},
        FINISHED_TEXT,
    )

    # The run is over, so the next apply reaches the restarter again.
    answered = await async_client.post("/apply", headers=headers)
    assert answered.json() == GOOD
    assert len(restarter.requests) == 1


# -- The config service holds no Docker client --


def _imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
        elif (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", getattr(node.func, "id", None))
            in ("import_module", "__import__")
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            roots.add(node.args[0].value.split(".")[0])
    return roots


def test_no_module_under_app_imports_docker():
    """No `import docker`, `from docker ...`, or importlib/__import__ of a literal
    `docker` anywhere under services/config/app. A name built at run time is not seen."""
    offenders = {
        path.name: roots
        for path in sorted(APP_DIR.glob("*.py"))
        if "docker" in (roots := _imported_roots(path))
    }
    assert offenders == {}


def test_the_import_scan_sees_each_spelling(tmp_path):
    for source in (
        "import docker\n",
        "import docker.errors as e\n",
        "from docker import from_env\n",
        "import importlib\nimportlib.import_module('docker')\n",
        "__import__('docker.models')\n",
    ):
        probe = tmp_path / "probe.py"
        probe.write_text(source)
        assert "docker" in _imported_roots(probe), source


def test_docker_ctl_imports_only_the_standard_library():
    roots = _imported_roots(Path(docker_ctl.__file__))
    assert roots, "no imports found; the parse is wrong"
    assert roots <= set(sys.stdlib_module_names) | {"__future__"}, roots


def test_docker_is_not_a_dependency_of_the_config_service():
    import tomllib

    pyproject = tomllib.loads((APP_DIR.parent / "pyproject.toml").read_text())
    names = [
        dep.split(">")[0].split("<")[0].split("=")[0].split("[")[0].strip().lower()
        for dep in pyproject["project"]["dependencies"]
    ]
    assert "docker" not in names, names
