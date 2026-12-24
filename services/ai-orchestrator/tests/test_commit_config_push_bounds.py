"""Issue #2042: a commit's configuration pushes wait for execution as long as a
configure may take, report a push with no answer as `unknown`, never `failed`, and end
together by one deadline (AI-COMMIT-16, AI-COMMIT-20).

Unit tests call `_apply_configs` directly: against a real local HTTP server that
answers late (so httpx's own read timeout is what fires), and against respx stubs that
raise each transport error or answer slowly. A functional test runs `POST /commit`
through the route. Every bound is a fraction of a second; no test waits long.
"""

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from app import config as config_module
from app.main import app
from app.schemas.generate import CommitDevice, CommitRequest
from app.services import committer
from app.services.committer import (
    CONFIGURE_PUSH_MARGIN_SECONDS,
    HTTP_TIMEOUT,
    PUSH_DEADLINE_IN_FLIGHT_TEXT,
    PUSH_DEADLINE_NOT_REACHED_TEXT,
    PUSH_NO_ANSWER_TEXT,
    _apply_configs,
    configure_push_timeout,
)
from httpx import ASGITransport, AsyncClient

from tests.test_commit import (
    CABLING_URL,
    DEVICE_A,
    DEVICE_B,
    EXECUTION_URL,
    RESERVATION_ID,
    RESERVATIONS_URL,
    TOPOLOGY_ID,
    _commit_body,
    _mock_devices_found,
    _mock_valid_validate,
    _user_token,
)

DEVICE_C = "cccccccc-cccc-cccc-cccc-cccccccccccc"
DEVICE_D = "dddddddd-dddd-dddd-dddd-dddddddddddd"
RUN_ID = "33333333-3333-3333-3333-333333333333"
SLACK_S = 2.0


def _req(device_ids: list[str], configured: set[str] | None = None) -> CommitRequest:
    configured = set(device_ids) if configured is None else configured
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
    return CommitRequest(
        topology_name="t",
        purpose="p",
        start_time=start,
        end_time=start + timedelta(hours=4),
        devices=[
            CommitDevice(
                role=f"r{i}",
                device_id=device_id,
                config={"vlan": 10} if device_id in configured else None,
                connection_type="Management",
            )
            for i, device_id in enumerate(device_ids)
        ],
        edges=[],
        apply_configs=True,
    )


async def _apply(client: httpx.AsyncClient, req: CommitRequest):
    return await _apply_configs(
        client, {"Authorization": "Bearer t"}, req, "user-1", RESERVATION_ID
    )


def _success(request: httpx.Request) -> httpx.Response:
    return httpx.Response(201, json={"id": RUN_ID, "status": "SUCCESS"})


# --- The per-push timeout --------------------------------------------------------


def test_the_margin_is_thirty_seconds_and_the_deadline_three_hundred():
    assert CONFIGURE_PUSH_MARGIN_SECONDS == 30.0
    assert config_module.Settings.model_fields["ai_commit_config_deadline_s"].default == 300.0


def test_the_push_waits_executions_configure_bound_plus_the_margin(monkeypatch):
    """Derived from EXECUTION_TIMEOUT_SECONDS, the variable execution reads: a raised
    execution bound raises the push's wait with it."""
    for bound in (30, 45, 300):
        monkeypatch.setattr(config_module.settings, "execution_timeout_seconds", bound)
        timeout = configure_push_timeout()
        assert timeout.read == bound + CONFIGURE_PUSH_MARGIN_SECONDS
        assert timeout.read > bound
        assert (timeout.connect, timeout.write, timeout.pool) == (HTTP_TIMEOUT,) * 3


async def test_each_push_is_sent_with_the_configure_timeout():
    seen: list[dict] = []

    def capture(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return _success(request)

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        with respx.mock as mock:
            mock.post(f"{EXECUTION_URL}/execute").mock(side_effect=capture)
            results = await _apply(client, _req([DEVICE_A, DEVICE_B]))
    assert [r.status for r in results] == ["success", "success"]
    assert [t["read"] for t in seen] == [60.0, 60.0]
    assert [t["connect"] for t in seen] == [HTTP_TIMEOUT, HTTP_TIMEOUT]


class _LateServer:
    """A real HTTP server on 127.0.0.1 that answers `POST /execute` after `delay_s`
    with a SUCCESS run, so the client's own read timeout is what is tested."""

    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s
        self.requests = 0

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        head = await reader.readuntil(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        await reader.readexactly(length)
        self.requests += 1
        try:
            await asyncio.sleep(self.delay_s)
            body = json.dumps({"id": RUN_ID, "status": "SUCCESS"}).encode()
            writer.write(
                b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    async def __aenter__(self) -> str:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}"

    async def __aexit__(self, *exc) -> None:
        self._server.close()


async def test_a_configure_answered_after_fifteen_seconds_scaled_is_its_real_outcome(
    monkeypatch,
):
    """The issue's case, scaled down: execution answers after the commit's other calls'
    timeout (HTTP_TIMEOUT, set here to 0.2 s) but inside its own configure bound plus the
    margin (0.6 s). The push records execution's answer, not a timeout."""
    monkeypatch.setattr(committer, "HTTP_TIMEOUT", 0.2)
    monkeypatch.setattr(committer, "CONFIGURE_PUSH_MARGIN_SECONDS", 0.6)
    monkeypatch.setattr(config_module.settings, "execution_timeout_seconds", 0)
    async with _LateServer(delay_s=0.4) as base_url:
        monkeypatch.setattr(config_module.settings, "execution_service_url", base_url)
        async with httpx.AsyncClient(timeout=0.2) as client:
            [result] = await _apply(client, _req([DEVICE_A]))
    assert (result.status, result.run_id, result.error) == ("success", RUN_ID, None)


async def test_a_configure_past_the_push_timeout_is_unknown_never_failed(monkeypatch):
    monkeypatch.setattr(committer, "CONFIGURE_PUSH_MARGIN_SECONDS", 0.2)
    monkeypatch.setattr(config_module.settings, "execution_timeout_seconds", 0)
    async with _LateServer(delay_s=1.0) as base_url:
        monkeypatch.setattr(config_module.settings, "execution_service_url", base_url)
        started = time.monotonic()
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            [result] = await _apply(client, _req([DEVICE_A]))
        elapsed = time.monotonic() - started
    assert result.status == "unknown"
    assert result.error == (
        "no answer from execution (ReadTimeout); the configure may still be running "
        "or may have finished"
    )
    assert result.run_id is None
    assert elapsed < 0.2 + SLACK_S


# --- Which transport errors are `failed` and which `unknown` ----------------------


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("t"),
        httpx.ReadError("t"),
        httpx.RemoteProtocolError("t"),
        httpx.WriteTimeout("t"),
        httpx.WriteError("t"),
        RuntimeError("anything else"),
    ],
    ids=lambda e: type(e).__name__,
)
async def test_a_push_that_may_have_reached_execution_is_unknown(error):
    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.post(f"{EXECUTION_URL}/execute").mock(side_effect=error)
            [result] = await _apply(client, _req([DEVICE_A]))
    assert result.status == "unknown"
    assert result.error == PUSH_NO_ANSWER_TEXT.format(error_class=type(error).__name__)


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("slow"),
        httpx.PoolTimeout("busy"),
        httpx.UnsupportedProtocol("bad"),
    ],
    ids=lambda e: type(e).__name__,
)
async def test_a_push_that_never_reached_execution_is_failed(error):
    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.post(f"{EXECUTION_URL}/execute").mock(side_effect=error)
            [result] = await _apply(client, _req([DEVICE_A]))
    assert result.status == "failed"
    assert result.error == f"request failed ({type(error).__name__})"


# --- The deadline over all pushes --------------------------------------------------


async def test_the_pushes_end_together_at_the_deadline(monkeypatch):
    """Each configure answers after 0.5 s; with a deadline of 0.8 s the first succeeds,
    the second is in flight at the deadline (`unknown`), the third is never attempted
    (`skipped` with the reason), and a device without a config stays plain `skipped`."""
    monkeypatch.setattr(config_module.settings, "ai_commit_config_deadline_s", 0.8)
    sent: list[str] = []

    async def slow(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["device_id"])
        await asyncio.sleep(0.5)
        return _success(request)

    started = time.monotonic()
    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.post(f"{EXECUTION_URL}/execute").mock(side_effect=slow)
            results = await _apply(
                client,
                _req([DEVICE_A, DEVICE_B, DEVICE_C, DEVICE_D], {DEVICE_A, DEVICE_B, DEVICE_C}),
            )
    elapsed = time.monotonic() - started

    assert [(r.device_id, r.status) for r in results] == [
        (DEVICE_A, "success"),
        (DEVICE_B, "unknown"),
        (DEVICE_C, "skipped"),
        (DEVICE_D, "skipped"),
    ]
    assert results[1].error == (
        "no answer from execution before the commit's 0.8s configuration limit; "
        "the configure may still be running or may have finished"
    )
    assert results[2].error == "not attempted: the commit's 0.8s configuration limit passed first"
    assert results[3].error is None
    assert sent == [DEVICE_A, DEVICE_B]
    assert elapsed < 0.8 + SLACK_S


async def test_the_devices_the_deadline_left_unattempted_are_logged_by_id_and_count(
    monkeypatch, caplog
):
    """A deadline that passes before the third and fourth pushes logs one warning with
    the count and the two device ids, and nothing of the configuration or of any
    result text; a device without a config is not counted as left unattempted."""
    monkeypatch.setattr(config_module.settings, "ai_commit_config_deadline_s", 0.3)

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.5)
        return _success(request)

    async with httpx.AsyncClient() as client:
        with respx.mock as mock, caplog.at_level("WARNING"):
            mock.post(f"{EXECUTION_URL}/execute").mock(side_effect=slow)
            await _apply(
                client,
                _req([DEVICE_A, DEVICE_B, DEVICE_C, DEVICE_D], {DEVICE_A, DEVICE_C, DEVICE_D}),
            )

    [record] = [r for r in caplog.records if r.getMessage() == "ai_commit_config_not_attempted"]
    assert record.not_attempted_count == 2
    assert record.device_ids == [DEVICE_C, DEVICE_D]
    assert record.reservation_id == RESERVATION_ID
    assert record.deadline_s == 0.3
    assert "vlan" not in caplog.text
    assert "configuration limit" not in caplog.text


async def test_nothing_is_logged_as_unattempted_when_every_push_was_tried(monkeypatch, caplog):
    monkeypatch.setattr(config_module.settings, "ai_commit_config_deadline_s", 5.0)
    async with httpx.AsyncClient() as client:
        with respx.mock as mock, caplog.at_level("WARNING"):
            mock.post(f"{EXECUTION_URL}/execute").mock(side_effect=_success)
            await _apply(client, _req([DEVICE_A, DEVICE_B]))

    assert [r for r in caplog.records if r.getMessage() == "ai_commit_config_not_attempted"] == []


def test_the_deadline_texts_name_the_default_in_whole_seconds():
    assert PUSH_DEADLINE_IN_FLIGHT_TEXT.format(deadline=f"{300.0:g}").startswith(
        "no answer from execution before the commit's 300s configuration limit"
    )
    assert PUSH_DEADLINE_NOT_REACHED_TEXT.format(deadline=f"{300.0:g}") == (
        "not attempted: the commit's 300s configuration limit passed first"
    )


async def test_pushes_inside_the_deadline_are_unchanged(monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_commit_config_deadline_s", 5.0)
    async with httpx.AsyncClient() as client:
        with respx.mock as mock:
            mock.post(f"{EXECUTION_URL}/execute").mock(side_effect=_success)
            results = await _apply(client, _req([DEVICE_A, DEVICE_B]))
    assert [(r.status, r.run_id, r.error) for r in results] == [("success", RUN_ID, None)] * 2


# --- Functional: through POST /commit ----------------------------------------------


async def test_commit_answers_each_devices_known_outcome_within_the_deadline(monkeypatch):
    """A booking that succeeded answers 200 with every push's outcome: a push with no
    answer is `unknown`, and the commit is never failed or rolled back for it."""
    monkeypatch.setattr(config_module.settings, "ai_commit_config_deadline_s", 0.8)

    async def execute(request: httpx.Request) -> httpx.Response:
        device_id = json.loads(request.content)["device_id"]
        if device_id == DEVICE_A:
            raise httpx.ReadTimeout("no answer")
        await asyncio.sleep(5.0)
        return _success(request)

    body = _commit_body(
        devices=[
            {
                "role": "fw-a",
                "device_id": DEVICE_A,
                "config": {"vlan": 10},
                "connection_type": "Management",
            },
            {
                "role": "fw-b",
                "device_id": DEVICE_B,
                "config": {"vlan": 20},
                "connection_type": "Management",
            },
        ],
        apply_configs=True,
    )
    started = time.monotonic()
    with respx.mock(assert_all_called=False) as mock:
        _mock_devices_found(mock)
        mock.post(f"{CABLING_URL}/topologies").respond(201, json={"id": TOPOLOGY_ID})
        mock.put(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(200, json={})
        _mock_valid_validate(mock)
        mock.post(f"{RESERVATIONS_URL}/").respond(201, json={"id": RESERVATION_ID})
        mock.post(f"{EXECUTION_URL}/execute").mock(side_effect=execute)
        delete = mock.delete(f"{CABLING_URL}/topologies/{TOPOLOGY_ID}").respond(204)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/commit", json=body, headers={"Authorization": f"Bearer {_user_token()}"}
            )
    elapsed = time.monotonic() - started

    assert resp.status_code == 200, resp.text
    answer = resp.json()
    assert (answer["topology_id"], answer["reservation_id"]) == (TOPOLOGY_ID, RESERVATION_ID)
    assert [(r["role"], r["status"]) for r in answer["config_results"]] == [
        ("fw-a", "unknown"),
        ("fw-b", "unknown"),
    ]
    assert answer["config_results"][0]["error"] == PUSH_NO_ANSWER_TEXT.format(
        error_class="ReadTimeout"
    )
    assert answer["config_results"][1]["error"] == PUSH_DEADLINE_IN_FLIGHT_TEXT.format(
        deadline="0.8"
    )
    assert not delete.called
    assert elapsed < 0.8 + SLACK_S
