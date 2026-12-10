"""The AI mock's HTTP surface, driven through the real server on a loopback port.

Raw sockets, so a test can send what an SDK never would (no Content-Length, a body
that is not JSON). The provider SDKs themselves are driven against the mock by
services/ai-orchestrator/tests/test_ai_mock_round_trip.py, through the
ai-orchestrator's own provider classes.
"""

from __future__ import annotations

import json
import socket
import time

import ai_mock
import pytest


def _send(server, raw: bytes) -> tuple[int, dict, bytes]:
    host, port = server.server_address[:2]
    with socket.create_connection((host, port), timeout=10) as sock:
        sock.sendall(raw)
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
            head, _, body = data.partition(b"\r\n\r\n")
            length = next(
                (
                    int(line.split(b":", 1)[1])
                    for line in head.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                ),
                None,
            )
            if length is not None and len(body) >= length:
                break
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return status, headers, body


def _request(server, method: str, path: str, body: bytes | None = None, length: bool = True):
    head = f"{method} {path} HTTP/1.1\r\nHost: ai-mock\r\nConnection: close\r\n"
    if body is not None and length:
        head += f"Content-Length: {len(body)}\r\n"
    return _send(server, head.encode() + b"\r\n" + (body or b""))


def _post_json(server, path: str, payload) -> tuple[int, dict, bytes]:
    return _request(server, "POST", path, json.dumps(payload).encode())


def _user(text: str) -> dict:
    return {"role": "user", "content": text}


def test_health_answers_ok(server):
    status, headers, body = _request(server, "GET", "/health")
    assert status == 200
    assert headers["content-type"] == "application/json"
    assert json.loads(body) == {"status": "ok", "model": "herd-ai-mock"}


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/v1/messages", 405),
        ("GET", "/v1/chat/completions", 405),
        ("POST", "/health", 405),
        ("GET", "/nope", 404),
        ("POST", "/v1/other", 404),
    ],
)
def test_other_paths_and_methods_are_refused(server, method, path, status):
    body = b"{}" if method == "POST" else None
    assert _request(server, method, path, body)[0] == status


def test_an_anthropic_request_gets_a_message(server):
    status, headers, body = _post_json(
        server, "/v1/messages", {"model": "m", "max_tokens": 5, "messages": [_user("hi")]}
    )
    assert status == 200
    assert headers["content-type"] == "application/json"
    message = json.loads(body)
    assert message["content"] == [{"type": "text", "text": ai_mock.PLAIN_ANSWER}]
    assert message["stop_reason"] == "end_turn"
    assert message["usage"]["input_tokens"] >= 1


def test_a_streamed_anthropic_request_gets_server_sent_events(server):
    status, headers, body = _post_json(
        server,
        "/v1/messages",
        {"model": "m", "max_tokens": 5, "stream": True, "messages": [_user("hi")]},
    )
    assert status == 200
    assert headers["content-type"] == "text/event-stream"
    frames = [f for f in body.decode().split("\n\n") if f]
    names = [f.split("\n", 1)[0].removeprefix("event: ") for f in frames]
    assert names[0] == "message_start" and names[-1] == "message_stop"
    text = "".join(
        json.loads(f.split("data: ", 1)[1])["delta"]["text"]
        for f in frames
        if f.startswith("event: content_block_delta")
    )
    assert text == ai_mock.PLAIN_ANSWER
    assert names.count("content_block_delta") >= 2


def test_a_stream_spaces_its_text_deltas(server, monkeypatch):
    """Each text delta is followed by the pause, so the stream takes at least one pause
    per word (a lower bound only: a slow host only makes it longer)."""
    monkeypatch.setattr(ai_mock, "STREAM_DELTA_SECONDS", 0.05)
    words = len(ai_mock.PLAIN_ANSWER.split())
    start = time.monotonic()
    status, _, _ = _post_json(server, "/v1/messages", {"stream": True, "messages": [_user("hi")]})
    assert status == 200
    assert time.monotonic() - start >= words * 0.05


def test_an_openai_request_gets_a_completion(server):
    status, _, body = _post_json(
        server, "/v1/chat/completions", {"model": "m", "messages": [_user("hi")]}
    )
    assert status == 200
    completion = json.loads(body)
    assert completion["choices"][0]["message"]["content"] == ai_mock.PLAIN_ANSWER
    assert completion["object"] == "chat.completion"


@pytest.mark.parametrize(
    ("path", "error_of"),
    [
        ("/v1/messages", lambda b: b["error"]["message"]),
        ("/v1/chat/completions", lambda b: b["error"]["message"]),
    ],
    ids=["anthropic", "openai"],
)
def test_an_unscripted_request_is_a_400_with_the_fixed_detail(server, path, error_of):
    payload = {
        "model": "m",
        "max_tokens": 5,
        "messages": [_user("herd-ai-mock:dance")],
        "tools": [{"name": "get_device", "input_schema": {}}]
        if path == "/v1/messages"
        else [{"type": "function", "function": {"name": "get_device"}}],
    }
    status, _, body = _post_json(server, path, payload)
    assert status == 400
    assert error_of(json.loads(body)) == ai_mock.UNSCRIPTED_DETAIL


def test_the_anthropic_error_shape(server):
    status, _, body = _request(server, "POST", "/v1/messages", b"not json")
    assert status == 400
    assert json.loads(body) == {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": "the body is not a valid request"},
    }


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[1, 2]", b'{"messages": "x"}', b"\xff\xfe"],
    ids=["not-json", "not-an-object", "bad-messages", "not-utf8"],
)
def test_a_malformed_body_is_a_400(server, body):
    status, _, answer = _request(server, "POST", "/v1/chat/completions", body)
    assert status == 400
    assert json.loads(answer)["error"]["message"] == "the body is not a valid request"


def test_a_body_without_a_length_is_refused(server):
    status, _, answer = _request(server, "POST", "/v1/messages", b"{}", length=False)
    assert status == 400
    assert json.loads(answer)["error"]["message"] == "a Content-Length is required"


def test_a_body_over_the_cap_is_refused_unread(server, monkeypatch):
    monkeypatch.setattr(ai_mock, "MAX_BODY_BYTES", 10)
    status, _, answer = _request(server, "POST", "/v1/messages", b"x" * 11)
    assert status == 413
    assert json.loads(answer)["error"]["message"] == "the request body is too large"


def test_a_body_at_the_cap_is_read(server, monkeypatch):
    payload = json.dumps({"messages": [_user("hi")]}).encode()
    monkeypatch.setattr(ai_mock, "MAX_BODY_BYTES", len(payload))
    assert _request(server, "POST", "/v1/messages", payload)[0] == 200


def test_each_request_is_logged_once_without_its_content(server, caplog):
    caplog.set_level("INFO", logger="ai_mock")
    _post_json(server, "/v1/messages", {"messages": [_user("secret-looking words")]})
    records = [r.getMessage() for r in caplog.records if r.name == "ai_mock"]
    assert records == ["POST /v1/messages 200 script=plain"]


def test_a_half_sent_body_is_dropped_after_the_timeout(server, monkeypatch):
    """A client that stops halfway through its body loses the connection after
    Handler.timeout seconds instead of holding a server thread for ever. The default
    is 30 seconds; the test shortens it on the class, which each new connection reads."""
    assert ai_mock.Handler.timeout == 30
    monkeypatch.setattr(ai_mock.Handler, "timeout", 0.3)
    host, port = server.server_address[:2]
    with socket.create_connection((host, port), timeout=10) as sock:
        sock.sendall(
            b'POST /v1/messages HTTP/1.1\r\nHost: ai-mock\r\nContent-Length: 100\r\n\r\n{"messages"'
        )
        started = time.monotonic()
        answer = sock.recv(65536)
        waited = time.monotonic() - started
    assert answer == b"", answer
    assert waited < 5, waited


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        # OpenAI: a tool call whose `function` is a string, not an object
        # (AttributeError in the reader).
        (
            "/v1/chat/completions",
            {
                "messages": [
                    _user("herd-ai-mock:read 11111111-2222-3333-4444-555555555555"),
                    {
                        "role": "assistant",
                        "tool_calls": [{"id": "c1", "type": "function", "function": "get_device"}],
                    },
                ],
                "tools": [{"type": "function", "function": {"name": "get_device"}}],
            },
        ),
        # Anthropic: a schema result whose allowed_keys is a number, not a list
        # (TypeError in the write script).
        (
            "/v1/messages",
            {
                "messages": [
                    _user("herd-ai-mock:write 11111111-2222-3333-4444-555555555555 h1"),
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "t1",
                                "name": "get_device_config_schema",
                                "input": {},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "t1",
                                "content": '{"allowed_keys": 5}',
                            }
                        ],
                    },
                ],
                "tools": [{"name": "get_device_config_schema", "input_schema": {}}],
            },
        ),
    ],
    ids=["openai-function-a-string", "anthropic-allowed-keys-a-number"],
)
def test_a_wrongly_typed_field_is_the_fixed_400(server, path, payload):
    status, _, answer = _post_json(server, path, payload)
    assert status == 400
    assert json.loads(answer)["error"]["message"] == "the body is not a valid request"


_DEVICE = "11111111-2222-3333-4444-555555555555"
_UNPAIRED = {
    "/v1/messages": {
        "messages": [
            {"role": "user", "content": "q"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "a"},
                    {"type": "tool_use", "id": "toolu_1", "name": "get_device", "input": {}},
                ],
            },
            {"role": "user", "content": "and now?"},
        ],
        "tools": [{"name": "get_device", "input_schema": {}}],
    },
    "/v1/chat/completions": {
        "messages": [
            {"role": "user", "content": "q"},
            {
                "role": "assistant",
                "content": "a",
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "get_device"}}
                ],
            },
            {"role": "user", "content": "and now?"},
        ],
        "tools": [{"type": "function", "function": {"name": "get_device"}}],
    },
}


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (
            "/v1/messages",
            {
                "type": "error",
                "error": {"type": "invalid_request_error", "message": ai_mock.UNPAIRED_DETAIL},
            },
        ),
        (
            "/v1/chat/completions",
            {
                "error": {
                    "message": ai_mock.UNPAIRED_DETAIL,
                    "type": "invalid_request_error",
                    "code": None,
                }
            },
        ),
    ],
    ids=["anthropic", "openai"],
)
def test_an_unpaired_history_is_a_400_in_the_providers_error_shape(
    server, caplog, path, expected, stream
):
    """A reply stored with its unanswered call, resent: the status and error type the
    real API gives an invalid request, with the fixed detail, before any script."""
    payload = dict(_UNPAIRED[path], stream=stream)
    with caplog.at_level("INFO", logger="ai_mock"):
        status, headers, body = _post_json(server, path, payload)
    assert status == 400
    assert headers["content-type"] == "application/json"
    assert json.loads(body) == expected
    records = [r.getMessage() for r in caplog.records if r.name == "ai_mock"]
    assert records == [f"POST {path} 400 script=unpaired"]


@pytest.mark.parametrize(
    "path,choice",
    [("/v1/messages", {"type": "none"}), ("/v1/chat/completions", "none")],
    ids=["anthropic", "openai"],
)
def test_tools_offered_with_a_tool_choice_of_none_get_the_plain_answer(server, path, choice):
    tools = _UNPAIRED[path]["tools"]
    payload = {
        "messages": [_user(f"herd-ai-mock:read {_DEVICE}")],
        "tools": tools,
        "tool_choice": choice,
    }
    status, _, body = _post_json(server, path, payload)
    assert status == 200
    answer = json.loads(body)
    if path == "/v1/messages":
        assert answer["content"] == [{"type": "text", "text": ai_mock.PLAIN_ANSWER}]
        assert answer["stop_reason"] == "end_turn"
    else:
        assert answer["choices"][0]["message"] == {
            "role": "assistant",
            "content": ai_mock.PLAIN_ANSWER,
        }


def test_end_with_call_streams_a_call_under_end_turn(server):
    payload = {
        "stream": True,
        "messages": [_user(f"herd-ai-mock:end-with-call {_DEVICE}")],
        "tools": _UNPAIRED["/v1/messages"]["tools"],
    }
    status, _, body = _post_json(server, "/v1/messages", payload)
    assert status == 200
    frames = [json.loads(f.split("data: ", 1)[1]) for f in body.decode().split("\n\n") if f]
    starts = [f["content_block"]["type"] for f in frames if f["type"] == "content_block_start"]
    assert starts == ["text", "tool_use"]
    [delta] = [f for f in frames if f["type"] == "message_delta"]
    assert delta["delta"]["stop_reason"] == "end_turn"


def test_a_refused_forced_choice_is_the_documented_400(server, caplog):
    """Issue #1950: an Anthropic forced choice whose question asks for it is refused
    with the status, error type, and message Anthropic documents for a model that
    does not support forced tool use; the same request under auto is answered by the
    tool's builder."""
    tool = {"name": "suggest_identity", "description": "d", "input_schema": {"type": "object"}}
    question = f"<template_name>EX4300</template_name>\n{ai_mock.REFUSE_FORCED_DIRECTIVE}"
    forced = {
        "messages": [_user(question)],
        "tools": [tool],
        "tool_choice": {"type": "tool", "name": "suggest_identity"},
    }
    with caplog.at_level("INFO", logger="ai_mock"):
        status, headers, body = _post_json(server, "/v1/messages", forced)
        assert status == 400
        assert headers["content-type"] == "application/json"
        assert json.loads(body) == {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": 'tool_choice: type "tool" and "any" are not supported for this model.',
            },
        }
        status, _, body = _post_json(
            server, "/v1/messages", dict(forced, tool_choice={"type": "auto"})
        )
    assert status == 200
    [block] = json.loads(body)["content"]
    assert (block["type"], block["name"], block["input"]["model"]) == (
        "tool_use",
        "suggest_identity",
        "EX4300",
    )
    records = [r.getMessage() for r in caplog.records if r.name == "ai_mock"]
    assert records == [
        "POST /v1/messages 400 script=refuse-forced",
        "POST /v1/messages 200 script=suggest_identity",
    ]
