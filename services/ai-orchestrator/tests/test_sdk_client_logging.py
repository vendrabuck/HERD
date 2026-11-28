"""Quieter request logging for httpx2 and the Anthropic SDK (OPS-LOG-8).

The Anthropic and OpenAI SDKs send through `httpx2`, a fork of httpx that logs its
per-request line under its own logger name. `herd_common.logging.setup_logging`
holds that logger at WARNING as it does `httpx`'s, and holds the Anthropic SDK's
own logger `anthropic` at INFO. The first two tests drive a real `httpx2` call
through a mock transport after setup_logging; the last two drive a real
`AsyncAnthropic` call through the same transport. Each reads what the service's
JSON handler wrote.
"""

import io
import json
import logging

import httpx2
import pytest
from anthropic import AsyncAnthropic
from herd_common.logging import HTTP_TRANSPORT_LOGGERS, QUIET_LOGGERS, SDK_LOGGERS, setup_logging

_URL = "https://sdk-user:Z4mq-value@provider.test/v1/messages?beta=1"
_SDK_BASE_URL = "https://provider.test:9443/llm"


@pytest.fixture
def service_log():
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    original_levels = {
        name: logging.getLogger(name).level
        for name in QUIET_LOGGERS + HTTP_TRANSPORT_LOGGERS + SDK_LOGGERS
    }
    buffer = io.StringIO()

    def _setup(level: str) -> io.StringIO:
        setup_logging("ai-orchestrator", level=level)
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


def _answer(request):
    return httpx2.Response(200, json={"ok": True}, extensions={"reason_phrase": b"Odd Reason"})


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
async def test_an_httpx2_request_writes_no_client_line_to_the_service_log(service_log, level):
    buffer = service_log(level)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_answer)) as client:
        response = await client.post(_URL, json={})
    logging.getLogger("herd.test").info("after the call")

    assert response.status_code == 200
    text = buffer.getvalue()
    assert [json.loads(line)["message"] for line in text.splitlines()] == ["after the call"]
    for fragment in ("sdk-user", "Z4mq-value", "provider.test", "HTTP Request", "Odd Reason"):
        assert fragment not in text, fragment


def test_the_httpx2_client_line_is_what_the_quiet_level_holds_back(service_log):
    """The precondition: with its logger at INFO the same client writes the line."""
    buffer = service_log("INFO")
    logging.getLogger("httpx2").setLevel(logging.INFO)

    with httpx2.Client(transport=httpx2.MockTransport(_answer)) as client:
        client.post(_URL, json={})

    assert "HTTP Request: POST" in buffer.getvalue()
    assert "provider.test" in buffer.getvalue()


def _message(request):
    return httpx2.Response(
        200,
        json={
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "test-model",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        },
    )


async def _sdk_call() -> str:
    async with AsyncAnthropic(
        api_key="test-key",
        base_url=_SDK_BASE_URL,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(_message)),
        max_retries=0,
    ) as client:
        message = await client.messages.create(
            model="test-model",
            max_tokens=5,
            messages=[{"role": "user", "content": "hello"}],
        )
    return message.content[0].text


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
async def test_an_anthropic_sdk_call_writes_only_the_services_own_line(service_log, level):
    """A real AsyncAnthropic call after setup_logging: the service log holds the
    test's own line and none of the SDK's or the client's, at INFO and at DEBUG."""
    buffer = service_log(level)

    text_answered = await _sdk_call()
    logging.getLogger("herd.test").info("after the call")

    assert text_answered == "hi"
    text = buffer.getvalue()
    assert [json.loads(line)["message"] for line in text.splitlines()] == ["after the call"]
    for fragment in ("provider.test", "HTTP Request", "Request options"):
        assert fragment not in text, fragment


async def test_the_anthropic_sdk_line_is_what_the_held_level_holds_back(service_log):
    """The precondition: with its logger following a DEBUG root the same call writes
    the SDK's request line, so the test above passing is the held level."""
    buffer = service_log("DEBUG")
    logging.getLogger("anthropic").setLevel(logging.NOTSET)

    await _sdk_call()

    assert "Sending HTTP Request: POST" in buffer.getvalue()
    assert "provider.test" in buffer.getvalue()
