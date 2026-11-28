import datetime
import io
import json
import logging
import uuid

import httpx
import pytest
from fastapi import FastAPI
from herd_common.logging import (
    HTTP_TRANSPORT_LOGGERS,
    QUIET_LOGGERS,
    SDK_LOGGERS,
    JSONFormatter,
    RequestLoggingMiddleware,
    setup_logging,
)
from httpx import ASGITransport, AsyncClient


def _make_record(msg="test message", level=logging.INFO, **extras):
    record = logging.LogRecord(
        name="test.logger",
        level=level,
        pathname="test.py",
        lineno=1,
        msg=msg,
        args=(),
        exc_info=None,
    )
    for key, value in extras.items():
        setattr(record, key, value)
    return record


def _record_with_extra(key, value):
    """Build a record and set one extra by name via setattr.

    Unlike _make_record(**{key: value}), this never risks the extra name
    colliding with _make_record's own "msg"/"level" parameters (relevant for
    an envelope-collision test that sets an extra literally named "level").
    """
    record = logging.LogRecord(
        name="test.logger",
        level=logging.INFO,
        pathname="test.py",
        lineno=1,
        msg="test message",
        args=(),
        exc_info=None,
    )
    setattr(record, key, value)
    return record


def test_json_formatter_basic_output():
    formatter = JSONFormatter("test-service")
    record = _make_record("hello world")
    output = json.loads(formatter.format(record))
    assert output["level"] == "INFO"
    assert output["service"] == "test-service"
    assert output["logger"] == "test.logger"
    assert output["message"] == "hello world"
    assert "timestamp" in output


def test_json_formatter_includes_extras():
    formatter = JSONFormatter("svc")
    record = _make_record(method="GET", path="/api/test", status_code=200)
    output = json.loads(formatter.format(record))
    assert output["method"] == "GET"
    assert output["path"] == "/api/test"
    assert output["status_code"] == 200


def test_json_formatter_ignores_unset_extras():
    formatter = JSONFormatter("svc")
    record = _make_record()
    output = json.loads(formatter.format(record))
    assert "method" not in output
    assert "path" not in output
    assert "status_code" not in output


def test_json_formatter_includes_exception():
    formatter = JSONFormatter("svc")
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname="test.py",
            lineno=1,
            msg="error happened",
            args=(),
            exc_info=sys.exc_info(),
        )
    output = json.loads(formatter.format(record))
    assert "exception" in output
    assert "ValueError" in output["exception"]
    assert "boom" in output["exception"]


def test_json_formatter_emits_unlisted_extras():
    # Issue #872: any extra, not just the old eleven-key allowlist, must
    # reach the formatted line.
    formatter = JSONFormatter("svc")
    record = _make_record(iteration=3, tool_names=["a", "b"])
    output = json.loads(formatter.format(record))
    assert output["iteration"] == 3
    assert output["tool_names"] == ["a", "b"]


def test_json_formatter_old_allowlisted_keys_unchanged():
    formatter = JSONFormatter("svc")
    record = _make_record(
        method="GET",
        path="/api/test",
        status_code=200,
        duration_ms=12.5,
        user_id="u1",
        action="login",
        email="a@example.com",
        username="alice",
        role="admin",
        device_id="d1",
        reservation_id="r1",
    )
    output = json.loads(formatter.format(record))
    assert output["method"] == "GET"
    assert output["path"] == "/api/test"
    assert output["status_code"] == 200
    assert output["duration_ms"] == 12.5
    assert output["user_id"] == "u1"
    assert output["action"] == "login"
    assert output["email"] == "a@example.com"
    assert output["username"] == "alice"
    assert output["role"] == "admin"
    assert output["device_id"] == "d1"
    assert output["reservation_id"] == "r1"


@pytest.mark.parametrize("colliding_key", ["service", "level", "timestamp", "logger", "exception"])
def test_json_formatter_envelope_collision_renamed(colliding_key):
    formatter = JSONFormatter("svc")
    record = _record_with_extra(colliding_key, "attacker-supplied")
    output = json.loads(formatter.format(record))
    # The envelope value survives untouched.
    if colliding_key == "exception":
        assert "exception" not in output  # no exc_info on this record
    else:
        assert output[colliding_key] != "attacker-supplied"
    # The colliding extra is renamed rather than dropped or overwriting.
    assert output[f"extra_{colliding_key}"] == "attacker-supplied"


def test_json_formatter_envelope_collision_exception_with_real_exc_info():
    import sys

    formatter = JSONFormatter("svc")
    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname="test.py",
            lineno=1,
            msg="error happened",
            args=(),
            exc_info=sys.exc_info(),
        )
    record.exception = "attacker-supplied"
    output = json.loads(formatter.format(record))
    assert "ValueError" in output["exception"]
    assert output["extra_exception"] == "attacker-supplied"


REDACTED_KEYS = [
    "password",
    "access_token",
    "internal_token",
    "Authorization",
    "client_secret",
    "api_key",
    "AI_API_KEY",
    "kek",
    "session_cookie",
    "credentials",
    # Plurals (#872 follow-up: a redundant (?!s(?:_|$)) exclusion swallowed
    # these; the two real token-counting keys are already covered by the
    # input_/output_ prefix exclusions, so the plural carve-out was a hole,
    # not a needed guard).
    "tokens",
    "access_tokens",
    "refresh_tokens",
    "api_tokens",
    "bearer_tokens",
    # New credential shapes (#872 follow-up).
    "jwt",
    "bearer",
    "private_key",
    "ssh_key",
    # SNMP community strings are credentials; the "context" extra carries
    # HERD_-prefixed device field_data, so a plain-text template field named
    # e.g. HERD_snmp_community would otherwise reach the log (#872 follow-up).
    "snmp_community",
    "community",
]


@pytest.mark.parametrize("key", REDACTED_KEYS)
def test_json_formatter_redacts_credential_shaped_keys(key):
    formatter = JSONFormatter("svc")
    secret_value = "sekrit-value-do-not-leak-8f2a"
    record = _make_record(**{key: secret_value})
    line = formatter.format(record)
    assert secret_value not in line
    output = json.loads(line)
    assert output[key] == "[redacted]"


NON_REDACTED_KEYS = {
    # ai_client token metering (#848/#872): counts, not secrets.
    "input_tokens": 120,
    "output_tokens": 45,
    # a database row id, not the token value itself.
    "token_id": "tok-1",
    # same counting shape as input_tokens/output_tokens.
    "token_count": 3,
    "error": "boom",
    "reason": "not_found",
    "device_id": "d1",
}


@pytest.mark.parametrize("key,value", list(NON_REDACTED_KEYS.items()))
def test_json_formatter_does_not_redact_lookalike_keys(key, value):
    formatter = JSONFormatter("svc")
    record = _make_record(**{key: value})
    output = json.loads(formatter.format(record))
    assert output[key] == value


def test_json_formatter_redacts_nested_dict_key():
    # A top-level key like "payload" is not itself credential-shaped, but a
    # credential-shaped key nested inside it must still be caught.
    formatter = JSONFormatter("svc")
    secret_value = "nested-secret-do-not-leak-a91c"
    record = _make_record(payload={"auth": {"password": secret_value}, "user": "alice"})
    line = formatter.format(record)
    assert secret_value not in line
    output = json.loads(line)
    assert output["payload"]["auth"]["password"] == "[redacted]"
    assert output["payload"]["user"] == "alice"


def test_json_formatter_redacts_dict_inside_list():
    formatter = JSONFormatter("svc")
    secret_value = "list-nested-secret-do-not-leak-77bd"
    record = _make_record(
        items=[{"name": "a", "token": secret_value}, {"name": "b", "token": "other"}]
    )
    line = formatter.format(record)
    assert secret_value not in line
    output = json.loads(line)
    assert output["items"][0]["name"] == "a"
    assert output["items"][0]["token"] == "[redacted]"
    assert output["items"][1]["token"] == "[redacted]"


def test_json_formatter_redaction_depth_cap():
    formatter = JSONFormatter("svc")
    secret_value = "too-deep-to-reach-do-not-leak-33fe"
    # Build a dict nested well past _MAX_REDACT_DEPTH (8), with a password
    # key buried at the bottom.
    deep = {"password": secret_value}
    for _ in range(12):
        deep = {"nested": deep}
    record = _make_record(payload=deep)
    line = formatter.format(record)
    # Either the depth cap or the redaction catches it first; either way the
    # secret value itself must never reach the line.
    assert secret_value not in line
    output = json.loads(line)
    node = output["payload"]
    saw_depth_limit = False
    for _ in range(20):
        if node == "<depth limit>":
            saw_depth_limit = True
            break
        if isinstance(node, dict) and "nested" in node:
            node = node["nested"]
            continue
        break
    assert saw_depth_limit, f"expected to hit the depth cap, got: {output['payload']!r}"


def test_json_formatter_redaction_does_not_mutate_caller_object():
    formatter = JSONFormatter("svc")
    original = {"auth": {"password": "sekrit"}, "list": [{"token": "sekrit2"}]}
    # Keep independent equality snapshots since we assert against the
    # original structure again after formatting.
    import copy

    snapshot = copy.deepcopy(original)
    record = _make_record(payload=original)
    formatter.format(record)
    assert original == snapshot
    assert original["auth"]["password"] == "sekrit"
    assert original["list"][0]["token"] == "sekrit2"


def test_json_formatter_redacts_non_string_nested_keys():
    formatter = JSONFormatter("svc")
    secret_value = "int-key-nested-secret-do-not-leak-5c10"
    # A dict with a non-string key; matching must coerce it with str() and
    # must not crash on it.
    record = _make_record(payload={"outer": {1: "fine", "password": secret_value}})
    line = formatter.format(record)
    assert secret_value not in line
    output = json.loads(line)
    assert output["payload"]["outer"]["password"] == "[redacted]"
    assert output["payload"]["outer"]["1"] == "fine"


def test_json_formatter_omits_reserved_attributes():
    formatter = JSONFormatter("svc")
    record = _make_record("hello")
    output = json.loads(formatter.format(record))
    for reserved in ("args", "msg", "levelno", "pathname", "taskName", "funcName", "process"):
        assert reserved not in output


def test_json_formatter_omits_none_extra():
    formatter = JSONFormatter("svc")
    record = _make_record(some_extra=None)
    output = json.loads(formatter.format(record))
    assert "some_extra" not in output


def test_json_formatter_serializes_uuid_datetime_and_raising_object():
    class Raises:
        def __str__(self):
            raise RuntimeError("cannot stringify")

    formatter = JSONFormatter("svc")
    record = _make_record(
        a_uuid=uuid.uuid4(),
        a_datetime=datetime.datetime(2026, 9, 24, 12, 0, 0),
        a_bad_object=Raises(),
        a_fine_value="still here",
    )
    output = json.loads(formatter.format(record))
    assert isinstance(output["a_uuid"], str)
    assert isinstance(output["a_datetime"], str)
    assert output["a_bad_object"] == "<unserializable>"
    assert output["a_fine_value"] == "still here"


def test_setup_logging_configures_root_logger():
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    original_noisy_levels = {
        name: logging.getLogger(name).level
        for name in QUIET_LOGGERS + HTTP_TRANSPORT_LOGGERS + SDK_LOGGERS
    }
    try:
        setup_logging("test-svc")
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0].formatter, JSONFormatter)
        # Noisy loggers suppressed
        assert QUIET_LOGGERS == (
            "uvicorn.access",
            "uvicorn.error",
            "sqlalchemy.engine",
            "httpx",
            "httpx2",
        )
        assert HTTP_TRANSPORT_LOGGERS == ("httpcore", "httpcore2")
        assert SDK_LOGGERS == ("anthropic",)
        for name in QUIET_LOGGERS:
            assert logging.getLogger(name).level == logging.WARNING, name
        for name in HTTP_TRANSPORT_LOGGERS + SDK_LOGGERS:
            assert logging.getLogger(name).level == logging.INFO, name
    finally:
        # setup_logging replaces the root logger's handlers wholesale (issue
        # #534 test-isolation follow-up): restore them so later tests in this
        # process see the same root logger they would have without this test
        # running (in particular, so pytest's own log-capture handler is not
        # left removed for the rest of the session).
        root.handlers.clear()
        root.handlers.extend(original_handlers)
        root.setLevel(original_level)
        for name, level in original_noisy_levels.items():
            logging.getLogger(name).setLevel(level)


@pytest.mark.asyncio
async def test_request_logging_middleware_emits_access_record(caplog):
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    @app.get("/ping")
    async def ping():
        return {"status": "ok"}

    caplog.set_level(logging.INFO, logger="herd.access")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/ping")
    assert response.status_code == 200

    records = [r for r in caplog.records if r.name == "herd.access"]
    assert records, "expected an access log record"
    record = records[-1]
    assert record.method == "GET"
    assert record.path == "/ping"
    assert record.status_code == 200
    assert isinstance(record.duration_ms, float)


def test_setup_logging_keeps_httpcore_debug_lines_out_even_at_debug_level():
    """httpcore's DEBUG lines carry outbound response headers (ADR 0016 log rule);
    LOG_LEVEL=DEBUG must not let them through."""
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    original_levels = {
        name: logging.getLogger(name).level
        for name in QUIET_LOGGERS + HTTP_TRANSPORT_LOGGERS + SDK_LOGGERS
    }
    try:
        setup_logging("test-svc", level="DEBUG")
        assert root.level == logging.DEBUG
        assert not logging.getLogger("httpcore.http11").isEnabledFor(logging.DEBUG)
        assert not logging.getLogger("httpcore2.http11").isEnabledFor(logging.DEBUG)
    finally:
        root.handlers.clear()
        root.handlers.extend(original_handlers)
        root.setLevel(original_level)
        for name, level in original_levels.items():
            logging.getLogger(name).setLevel(level)


def test_setup_logging_holds_the_anthropic_sdk_logger_at_info_even_at_debug_level():
    """The Anthropic SDK's DEBUG lines repeat the request; LOG_LEVEL=DEBUG must not
    let them through, and its INFO line (a retry) still follows the root."""
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    original_levels = {
        name: logging.getLogger(name).level
        for name in QUIET_LOGGERS + HTTP_TRANSPORT_LOGGERS + SDK_LOGGERS
    }
    try:
        setup_logging("test-svc", level="DEBUG")
        assert root.level == logging.DEBUG
        sdk_client = logging.getLogger("anthropic._base_client")
        assert not sdk_client.isEnabledFor(logging.DEBUG)
        assert sdk_client.isEnabledFor(logging.INFO)
        assert logging.getLogger("openai._base_client").isEnabledFor(logging.DEBUG)
    finally:
        root.handlers.clear()
        root.handlers.extend(original_handlers)
        root.setLevel(original_level)
        for name, level in original_levels.items():
            logging.getLogger(name).setLevel(level)


# -- Quieter request logging: outbound HTTP client lines --

_CLIENT_URL = "https://svc-user:Q7rk-value@upstream.test:8443/v1/things?page=2"


@pytest.fixture
def service_log():
    """setup_logging as a service runs it, its JSON handler writing to a buffer; the
    root logger and every level setup_logging sets are restored afterwards."""
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    original_levels = {
        name: logging.getLogger(name).level
        for name in QUIET_LOGGERS + HTTP_TRANSPORT_LOGGERS + SDK_LOGGERS
    }
    buffer = io.StringIO()

    def _setup(level: str) -> io.StringIO:
        setup_logging("test-svc", level=level)
        root.handlers[0].setStream(buffer)
        return buffer

    try:
        yield _setup
    finally:
        root.handlers.clear()
        root.handlers.extend(original_handlers)
        root.setLevel(original_level)
        for name, level in original_levels.items():
            logging.getLogger(name).setLevel(level)


def _answer(request: httpx.Request) -> httpx.Response:
    return httpx.Response(418, json={"ok": True}, extensions={"reason_phrase": b"Odd Reason"})


def _assert_no_client_line(text: str) -> None:
    assert "svc-user" not in text
    assert "Q7rk-value" not in text
    assert "upstream.test" not in text
    assert "HTTP Request" not in text
    assert "Odd Reason" not in text


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
def test_an_outbound_request_writes_no_client_line_to_the_service_log(service_log, level):
    """A real httpx call through a mock transport, after setup_logging: the service
    log holds its own line and none of the client's (no request line, no part of the
    URL, no reason phrase), at INFO and at DEBUG."""
    buffer = service_log(level)

    with httpx.Client(transport=httpx.MockTransport(_answer)) as client:
        response = client.get(_CLIENT_URL)
    logging.getLogger("herd.test").info("after the call")

    assert response.status_code == 418
    text = buffer.getvalue()
    assert [json.loads(line)["message"] for line in text.splitlines()] == ["after the call"]
    _assert_no_client_line(text)


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
async def test_an_async_outbound_request_writes_no_client_line_to_the_service_log(
    service_log, level
):
    """The async client logs its request line from its own code path; it is held
    back the same way."""
    buffer = service_log(level)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_answer)) as client:
        response = await client.get(_CLIENT_URL)
    logging.getLogger("herd.test").info("after the call")

    assert response.status_code == 418
    text = buffer.getvalue()
    assert [json.loads(line)["message"] for line in text.splitlines()] == ["after the call"]
    _assert_no_client_line(text)


def test_the_client_line_is_what_the_quiet_level_holds_back(service_log):
    """The precondition of the two tests above: with its logger at INFO the same call
    does write the request line, so their passing is the level, not a client that
    stopped logging."""
    buffer = service_log("INFO")
    logging.getLogger("httpx").setLevel(logging.INFO)

    with httpx.Client(transport=httpx.MockTransport(_answer)) as client:
        client.get(_CLIENT_URL)

    assert "HTTP Request: GET" in buffer.getvalue()
    assert "upstream.test" in buffer.getvalue()
