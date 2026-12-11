"""The shared request-validation (422) handler, herd_common.validation_errors.

FastAPI's default handler renders every pydantic error with its `input` (the
submitted value; for a missing field, the whole body) and `ctx`, and Starlette
cannot encode a lone surrogate, so a surrogate in the echoed input turned the 422
into a 500. The shared handler renders each error as exactly `{type, loc, msg}` and
replaces any lone surrogate in `loc` or `msg` with U+FFFD. These tests pin the
renderer directly and through a small app that installs it; each service's own
suite pins it through that service's real app.
"""

from __future__ import annotations

import ctypes
import encodings.utf_16_le
import json
import os
import platform
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from herd_common.validation_errors import (
    DEFAULT_MAX_REQUEST_BODY_BYTES,
    LARGE_JSON_BODY_BYTES,
    LONE_SURROGATE_BODY_ERROR,
    RENDERED_KEYS,
    STRING_UNICODE_MSG,
    STRING_UNICODE_TYPE,
    LimitRequestBody,
    RefuseLoneSurrogates,
    _raw_text_holds_a_lone_surrogate,
    holds_lone_surrogate,
    install_validation_errors,
    render_validation_errors,
    restrict_validation_error_schema,
    validation_error_handler,
)
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.middleware.base import BaseHTTPMiddleware

from tests._cost import CallProfile, call_profile, cpu_ratio, growth_ratios

MARKER = "canary-Secret-7q"


async def _render(errors: list[dict]) -> tuple[int, object]:
    response = await validation_error_handler(None, RequestValidationError(errors))
    return response.status_code, json.loads(response.body)


async def test_the_handler_keeps_type_loc_msg_and_drops_input_ctx_and_everything_else():
    status, body = await _render(
        [
            {
                "type": "string_too_short",
                "loc": ("body", "password"),
                "msg": "String should have at least 8 characters",
                "input": "secret-pw",
                "ctx": {"min_length": 8},
                "url": "https://errors.pydantic.dev/",
            },
            {
                "type": "missing",
                "loc": ("body", "email"),
                "msg": "Field required",
                "input": {"password": "secret-pw"},
            },
        ]
    )
    assert status == 422
    assert body == {
        "detail": [
            {
                "type": "string_too_short",
                "loc": ["body", "password"],
                "msg": "String should have at least 8 characters",
            },
            {"type": "missing", "loc": ["body", "email"], "msg": "Field required"},
        ]
    }


async def test_the_handler_replaces_a_lone_surrogate_in_loc_and_msg_and_keeps_integers():
    """Defensive: no route is known to put a surrogate in `loc` or `msg`
    (pydantic refuses a string holding one as `string_unicode`), but a 500 is the
    cost of being wrong, so the handler never assumes it."""
    status, body = await _render(
        [
            {
                "type": "extra_forbidden",
                "loc": ("body", "a\ud800b", 3),
                "msg": "found `\udfff` at 1",
                "input": "\ud800",
            }
        ]
    )
    assert status == 422
    assert body == {
        "detail": [
            {
                "type": "extra_forbidden",
                "loc": ["body", "a�b", 3],
                "msg": "found `�` at 1",
            }
        ]
    }


async def test_the_handler_keeps_honest_non_ascii_text_unchanged():
    status, body = await _render(
        [{"type": "value_error", "loc": ("body", "full_name"), "msg": "Caf\u00e9 \U0001f511"}]
    )
    assert status == 422
    assert body["detail"][0]["msg"] == "Caf\u00e9 \U0001f511"


def test_render_takes_any_iterable_of_errors_and_an_error_without_a_loc():
    assert render_validation_errors(iter([{"type": "t", "msg": "m"}])) == [
        {"type": "t", "loc": [], "msg": "m"}
    ]


def test_restrict_leaves_a_document_without_the_component_alone():
    document = {"openapi": "3.1.0", "paths": {}}
    assert restrict_validation_error_schema(document) == {"openapi": "3.1.0", "paths": {}}


# -- Installed on an app ----------------------------------------------------------------


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    data: dict[str, str]


def _app() -> FastAPI:
    app = FastAPI()
    install_validation_errors(app, max_body_bytes=DEFAULT_MAX_REQUEST_BODY_BYTES)

    @app.post("/things")
    async def create(body: _Body):
        return {"ok": True}

    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def test_install_registers_the_handler_for_request_validation_errors():
    app = _app()
    assert app.exception_handlers[RequestValidationError] is validation_error_handler


def test_install_makes_the_openapi_document_advertise_exactly_the_rendered_keys():
    app = _app()
    component = app.openapi()["components"]["schemas"]["ValidationError"]
    assert set(component["properties"]) == set(RENDERED_KEYS) == {"type", "loc", "msg"}
    assert sorted(component["required"]) == ["loc", "msg", "type"]
    assert app.openapi() is app.openapi()  # built once, then cached


@pytest.mark.parametrize(
    "raw",
    [
        # missing `name`: the default handler's `input` was the whole body
        b'{"data": {"password": "' + MARKER.encode() + b'"}}',
        # wrong type for a data value, next to a marker value
        b'{"name": "n", "data": {"password": "' + MARKER.encode() + b'", "n": 5}}',
        # a lone surrogate in a value: the default handler answered 500
        b'{"data": {"password": "' + MARKER.encode() + b'\\ud800"}}',
    ],
    ids=["missing", "wrong_type", "lone_surrogate"],
)
async def test_an_installed_app_never_echoes_the_body(raw):
    async with _client(_app()) as client:
        resp = await client.post(
            "/things", content=raw, headers={"Content-Type": "application/json"}
        )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail and all(set(error) == set(RENDERED_KEYS) for error in detail)
    assert MARKER.encode() not in resp.content


async def test_an_installed_app_still_names_a_refused_key_in_loc():
    """The documented limit: `loc` names the keys the caller sent."""
    async with _client(_app()) as client:
        resp = await client.post("/things", json={"name": "n", "data": {}, MARKER: "v"})
    assert resp.status_code == 422
    assert resp.json()["detail"] == [
        {
            "type": "extra_forbidden",
            "loc": ["body", MARKER],
            "msg": "Extra inputs are not permitted",
        }
    ]


# -- A validator's own message ----------------------------------------------------------


class _Quoting(BaseModel):
    plain: str = ""
    quoted: str = ""

    @field_validator("plain")
    @classmethod
    def _plain(cls, value: str) -> str:
        raise ValueError(f"bad {value}")

    @field_validator("quoted")
    @classmethod
    def _quoted(cls, value: str) -> str:
        raise ValueError(f"bad {value!r}")


def _quoting_app(*, refuse: bool = False) -> FastAPI:
    """Without the body check by default: these tests pin what pydantic-core does with a
    validator's message, which the check now keeps a request body from reaching
    (OPS-VALID-5 stays the rule for any other data a validator sees)."""
    app = FastAPI()
    install_validation_errors(
        app, max_body_bytes=DEFAULT_MAX_REQUEST_BODY_BYTES, refuse_lone_surrogates=refuse
    )

    @app.post("/q")
    async def q(body: _Quoting):
        return {"ok": True}

    return app


async def test_a_validator_message_holding_a_lone_surrogate_is_a_500_the_handler_cannot_see():
    """The rule for validator authors (OPS-VALID-5): a plain `str` takes a lone
    surrogate, and pydantic-core cannot build an error whose message holds one. It
    raises UnicodeEncodeError instead of a validation error, so this handler never
    runs and the route answers 500. If a pydantic-core upgrade changes that, this
    test says so."""
    transport = ASGITransport(app=_quoting_app(), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/q", content=b'{"plain": "Z\\ud800"}', headers={"Content-Type": "application/json"}
        )
    assert resp.status_code == 500


async def test_with_the_body_check_a_validator_never_sees_a_lone_surrogate():
    async with _client(_quoting_app(refuse=True)) as client:
        resp = await client.post(
            "/q", content=b'{"plain": "Z\\ud800"}', headers={"Content-Type": "application/json"}
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == [
        {"type": "string_unicode", "loc": ["body"], "msg": STRING_UNICODE_MSG}
    ]


async def test_a_validator_message_quoting_with_repr_is_a_clean_422():
    async with _client(_quoting_app()) as client:
        resp = await client.post(
            "/q", content=b'{"quoted": "Z\\ud800"}', headers={"Content-Type": "application/json"}
        )
    assert resp.status_code == 422
    assert resp.json()["detail"] == [
        {"type": "value_error", "loc": ["body", "quoted"], "msg": "Value error, bad 'Z\\ud800'"}
    ]


# -- A lone surrogate is refused at the body (issues #1456, #1458, #1459) --------------

SUR = chr(0xD800)  # built, so no source escape is decoded early
LOW = chr(0xDFFF)
PAIR = "\U0001f511"  # one code point outside the BMP: a surrogate PAIR as JSON escapes
ONE_ITEM = [{"type": "string_unicode", "loc": ["body"], "msg": STRING_UNICODE_MSG}]
_JSON = {"content-type": "application/json"}


def _esc(value) -> bytes:
    """A JSON body with every non-ASCII code point escaped, so a lone surrogate reaches
    the app exactly as written (`json=` cannot send one)."""
    return json.dumps(value, ensure_ascii=True).encode("ascii")


def test_the_message_is_pydantics_own_for_a_constrained_string():
    class Bounded(BaseModel):
        s: str = Field(max_length=50)

    with pytest.raises(ValidationError) as caught:
        Bounded.model_validate({"s": "x" + SUR})
    (error,) = caught.value.errors()
    assert (error["type"], error["msg"]) == (STRING_UNICODE_TYPE, STRING_UNICODE_MSG)
    assert LONE_SURROGATE_BODY_ERROR == ONE_ITEM[0]


@pytest.mark.parametrize(
    ("body", "refused"),
    [
        (b'{"a": "x\\ud800"}', True),
        (b'{"a": "x\\uDBFF"}', True),
        (b'{"a": "\\udc00x"}', True),
        (b'{"a": "x\\udE00"}', True),  # a hex digit in either case
        (b'{"\\udfff": 1}', True),
        (b'"\\ud800"', True),
        (b'{"a": [1, {"b": "\\ud800"}]}', True),
        # a surrogate written as raw UTF-8 bytes: json.loads decodes with surrogatepass
        ('{"a": "x\ud800"}'.encode("utf-8", "surrogatepass"), True),
        # a UTF-16 document, which JSON detects from its NUL bytes
        ('{"a": "x\ud800"}'.encode("utf-16-le", "surrogatepass"), True),
        ('{"a": "x\ud800\u0090"}'.encode("utf-16-le", "surrogatepass"), True),
        ('{"a": "\\ud83d\\ude00"}'.encode("utf-16"), False),
        # a pair is one code point, but only when both halves are real escapes
        (b'{"a": "\\\\ud83d\\ude00"}', True),
        (b'{"a": "\\ud83d\\\\ude00"}', True),
        (b'{"a": "\\ud83d\\ud83d\\ude00"}', True),
        (b'{"a": "\\ud83d\\ude00\\ude00"}', True),
        (b'{"a": "\\n\\"\\u0041\\udc00"}', True),
        (b'{"a": "\\ud800\\udc00\\n", "b": "x\\udfff"}', True),
        # a member a later duplicate key replaces is refused all the same
        (b'{"a": "\\ud800", "a": "ok"}', True),
        # an escaped backslash followed by text that reads like an escape
        (b'{"a": "\\\\ud800"}', False),
        (b'{"a": "\\\\\\ud800"}', True),  # a backslash pair, then a real escape
        (b'{"a": "\\\\\\\\ud800"}', False),
        (b'{"a": "\\ud83d\\udd11"}', False),
        (b'{"a": "\\uD83D\\uDD11"}', False),
        (b'{"a": "\\ud55c \\uD7A3 \\ufffd \\uFFFD \\ue000"}', False),  # near, not surrogates
        ('{"a": "한"}'.encode(), False),
        (b"\xef\xbb\xbf" + b'{"a": "\\ud800"}', True),
        # not JSON: decided from the text alone, never parsed (OPS-VALID-6)
        (b'{"a": "x\\ud800"', True),
        (b"a=\\ud800", True),
        (b'{"a": "x"', False),
        (b"", False),
    ],
    ids=[
        "value",
        "uppercase_hex",
        "low_first",
        "mixed_case_low",
        "key",
        "bare_string",
        "nested",
        "raw_utf8_bytes",
        "utf16",
        "utf16_valid_utf8_lookalike",
        "utf16_pair",
        "escaped_backslash_then_pair",
        "pair_then_escaped_backslash",
        "high_high_low",
        "high_low_low",
        "low_after_other_escapes",
        "pair_then_lone_low_elsewhere",
        "duplicate_key",
        "escaped_backslash",
        "backslash_pair_then_escape",
        "two_backslash_pairs",
        "valid_pair",
        "valid_pair_uppercase",
        "near_escapes",
        "hangul_raw",
        "utf8_bom",
        "malformed_json",
        "not_json",
        "malformed_clean",
        "empty",
    ],
)
def test_the_raw_scan(body, refused):
    assert _raw_text_holds_a_lone_surrogate(body) is refused


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"a": ["x", {"b": "y" + SUR}]}, True),
        ({"k" + LOW: 1}, True),
        ({"a": [PAIR, "café", 1, None]}, False),
        ({1, 2}, False),  # not JSON data: walked, nothing found
        ([0] * 40 + [{"x": [type("S", (str,), {})("x" + SUR)]}], True),  # a str subclass
    ],
    ids=["nested_value", "key", "clean", "not_json", "str_subclass"],
)
def test_holds_lone_surrogate(value, expected):
    assert holds_lone_surrogate(value) is expected


# Where `json.dumps` stops is the interpreter's, not HERD's (issue #1487). Python 3.12
# and 3.13 count C recursion against a fixed limit: 3.12 serializes a list nested 9,997
# deep and refuses 9,998, 3.13 serializes 9,998 and refuses 9,999. Python 3.14 checks
# the real stack instead, so the depth varies by build and by stack size; 3.14.3 on
# 64-bit Linux, for example, refuses about 58,000 in 8 MiB, about 7,000 in 1 MiB, and
# serializes 2,000,000 in an unlimited main-thread stack. So no fixed depth is too deep
# everywhere; these tests find the depth on the interpreter that runs them, in a thread
# whose stack size they set, so the depth found does not depend on `ulimit -s` either.
_STACK_BYTES = 8 * 1024 * 1024
# The deepest nesting the search tries: far above any depth an 8 MiB thread reaches on
# the interpreters measured (under 75,000), so reaching it means `json.dumps` stopped
# refusing deep values, and the search fails instead of going further.
_DEEPEST_SEARCHED = 2_048_000


def _nested(leaf: object, depth: int) -> object:
    deep = leaf
    for _ in range(depth):
        deep = [deep]
    return deep


def _serializes(value: object) -> bool:
    try:
        json.dumps(value, ensure_ascii=False)
    except RecursionError:
        return False
    return True


def _shallowest_depth_too_deep_to_serialize() -> int:
    """The smallest nesting depth `json.dumps` refuses with RecursionError, here."""
    fits, too_deep = 0, 1_000
    while _serializes(_nested("ok", too_deep)):
        fits, too_deep = too_deep, too_deep * 2
        assert too_deep <= _DEEPEST_SEARCHED, "json.dumps serialized every depth searched"
    while too_deep - fits > 1:
        middle = (fits + too_deep) // 2
        if _serializes(_nested("ok", middle)):
            fits = middle
        else:
            too_deep = middle
    return too_deep


# The thread's stack must really be `_STACK_BYTES` (issue #1895, found in the OIDC
# depth table first). glibc hands a new thread a freed stack from its cache when that
# stack is at least the size asked and at most four times it, so once another test's
# thread with a larger stack has ended, a thread asked for 8 MiB can run on up to 32
# MiB, and 3.14 sizes its check from the stack the thread really has. So
# `_in_a_thread_with_a_fixed_stack` reads the stack each thread got and runs the check
# only in one that has `_STACK_BYTES`, holding every larger one until the check ends so
# the C library cannot hand it out again. The most threads it starts for one check:
_MAX_STACK_TRIES = 32


def _thread_stack_bytes() -> int | None:
    """The calling thread's stack size as the C library reports it
    (`pthread_getattr_np`, the call CPython 3.14 sizes its stack check from), or None
    where the C library is not glibc or has no such call: the stack cache this check
    exists for is glibc's, and only glibc reports exactly the size asked, so elsewhere
    the check runs with no stack check and no ctypes call is made."""
    if platform.libc_ver()[0] != "glibc":
        return None
    libc = ctypes.CDLL(None)
    getattr_np = getattr(libc, "pthread_getattr_np", None)
    if getattr_np is None:
        return None
    libc.pthread_self.restype = ctypes.c_ulong
    getattr_np.argtypes = [ctypes.c_ulong, ctypes.c_void_p]
    attr = ctypes.create_string_buffer(256)  # pthread_attr_t is 56 or 64 bytes
    assert getattr_np(libc.pthread_self(), attr) == 0
    try:
        size = ctypes.c_size_t()
        assert libc.pthread_attr_getstacksize(attr, ctypes.byref(size)) == 0
        return size.value
    finally:
        libc.pthread_attr_destroy(attr)


@dataclass
class _StackTry:
    """One thread `_in_a_thread_with_a_fixed_stack` started: whether its stack is the
    size asked (`fits`, set before `decided`), and what its check returned or raised."""

    decided: threading.Event = field(default_factory=threading.Event)
    fits: bool = False
    results: list = field(default_factory=list)
    raised: list = field(default_factory=list)


def _start_with_a_fixed_stack(
    check: Any, release: threading.Event, stack_bytes: int
) -> tuple[threading.Thread, _StackTry]:
    """Start a thread asked for a `stack_bytes` stack. If it got that stack it runs
    `check()`; if not, it waits for `release` without running anything."""
    attempt = _StackTry()

    def run() -> None:
        try:
            size = _thread_stack_bytes()
            attempt.fits = size is None or size == stack_bytes
        except BaseException as exc:  # handed back to the test's own thread
            attempt.raised.append(exc)
        attempt.decided.set()
        if attempt.raised:
            return
        if not attempt.fits:
            release.wait()
            return
        try:
            attempt.results.append(check())
        except BaseException as exc:  # handed back to the test's own thread
            attempt.raised.append(exc)

    previous = threading.stack_size(stack_bytes)
    try:
        thread = threading.Thread(target=run)
        thread.start()
    finally:
        threading.stack_size(previous)
    attempt.decided.wait()
    return thread, attempt


def _in_a_thread_with_a_fixed_stack(check: Any) -> Any:
    """Run `check()` in a thread whose stack is `_STACK_BYTES` and return its result;
    re-raise what it raised. A thread the C library gave a larger stack runs nothing
    and is held until the check ends, and another is started."""
    stack_bytes = _STACK_BYTES
    release = threading.Event()
    held: list[threading.Thread] = []
    try:
        for _ in range(_MAX_STACK_TRIES):
            thread, attempt = _start_with_a_fixed_stack(check, release, stack_bytes)
            if not attempt.fits and not attempt.raised:
                held.append(thread)
                continue
            thread.join()
            if attempt.raised:
                raise attempt.raised[0]
            return attempt.results[0]
        raise AssertionError(f"no thread got a {stack_bytes}-byte stack in {_MAX_STACK_TRIES}")
    finally:
        release.set()
        for thread in held:
            thread.join()


def _start_a_held_thread(stack_bytes: int) -> tuple[threading.Thread, threading.Event, int]:
    """Start a thread asked for a `stack_bytes` stack that waits for the event returned;
    return the thread, the event, and the stack size the thread reports."""
    release = threading.Event()
    reported = threading.Event()
    sizes: list[int | None] = []

    def run() -> None:
        try:
            sizes.append(_thread_stack_bytes())
        finally:
            reported.set()
        release.wait()

    previous = threading.stack_size(stack_bytes)
    try:
        thread = threading.Thread(target=run)
        thread.start()
    finally:
        threading.stack_size(previous)
    reported.wait()
    assert sizes and sizes[0] is not None, "the thread could not read its stack size"
    return thread, release, sizes[0]


def _end(thread: threading.Thread, release: threading.Event) -> None:
    """Release `thread` and wait until the kernel has removed it from
    /proc/self/task. glibc hands a cached stack out again only once its thread's id is
    cleared, which the kernel does before it removes the thread from /proc; on 3.12,
    which detaches its threads, `join` can return while the thread is still exiting."""
    release.set()
    thread.join()
    task = f"/proc/self/task/{thread.native_id}"
    for _ in range(10_000):
        if not os.path.exists(task):
            return
        time.sleep(0.001)
    raise AssertionError(f"thread {thread.native_id} still in /proc/self/task")


def _leave_a_free_stack_newest_in_the_cache(stack_bytes: int) -> None:
    """Leave a free stack of exactly `stack_bytes` as the newest in glibc's stack cache,
    whatever the cache held before. Threads asked for `stack_bytes` are started and held
    until one reports exactly that size (each larger cached stack an earlier one took
    stays taken, so a later one cannot get it). The larger ones end first, then the
    exact one, each waited for until the kernel has removed it. When the cache passes
    its size limit (40 MiB by default) glibc frees its oldest free stacks first, and
    one stack of `stack_bytes` is under that limit, so this one stays."""
    held: list[tuple[threading.Thread, threading.Event]] = []
    try:
        for _ in range(_MAX_STACK_TRIES):
            thread, release, size = _start_a_held_thread(stack_bytes)
            held.append((thread, release))
            if size == stack_bytes:
                return
        raise AssertionError(f"no thread got a {stack_bytes}-byte stack in {_MAX_STACK_TRIES}")
    finally:
        for thread, release in held:  # in start order: the exact one, if any, is last
            _end(thread, release)


def test_the_check_runs_in_a_thread_whose_stack_is_the_size_asked_for(monkeypatch):
    """Whatever glibc's stack cache holds when the test starts, the check runs on a stack
    of exactly the size asked although the first thread started gets a larger one.
    glibc hands a new thread a free cached stack of exactly the size asked if it has
    one, else the smallest free one at least that size and at most about four times
    it, else a new one. The size asked is one no other test asks for, so no stack of it
    is cached; a free stack of twice that size is left newest in the cache first, so
    the first thread started gets a cached stack larger than asked, and the test
    asserts that it did before it asserts where the check ran. Mutation: running the
    check in the first thread started, whatever its stack, runs it on that larger
    stack."""
    if _thread_stack_bytes() is None:
        pytest.skip("the C library is not glibc: no stack cache to defeat, no size to read")
    if not os.path.isdir("/proc/self/task"):
        pytest.skip("no /proc/self/task: no way to wait until a thread's stack is free")
    asked = 6 * 1024 * 1024 + 64 * 1024
    _leave_a_free_stack_newest_in_the_cache(2 * asked)

    read_stack = _thread_stack_bytes
    reported: list[int | None] = []

    def recorded() -> int | None:
        size = read_stack()
        reported.append(size)
        return size

    monkeypatch.setitem(globals(), "_thread_stack_bytes", recorded)
    monkeypatch.setitem(globals(), "_STACK_BYTES", asked)
    ran_on = _in_a_thread_with_a_fixed_stack(read_stack)

    assert reported[0] > asked, f"the first thread got {reported[0]} bytes: nothing tested"
    assert ran_on == asked


def test_holds_lone_surrogate_on_a_value_too_deep_to_serialize():
    """At twice the depth `json.dumps` refuses, only the walk can answer: the value is
    asserted unserializable first, so a pass here is the walk's answer."""

    def check() -> None:
        depth = 2 * _shallowest_depth_too_deep_to_serialize()
        for leaf, expected in ((SUR, True), ("ok", False)):
            deep = _nested(leaf, depth)
            with pytest.raises(RecursionError):
                json.dumps(deep, ensure_ascii=False)
            assert holds_lone_surrogate(deep) is expected

    _in_a_thread_with_a_fixed_stack(check)


def test_holds_lone_surrogate_answers_at_every_depth_where_serializing_stops():
    """For every depth on both sides of where `json.dumps` stops on this interpreter, and
    on both sides of the fixed limits of 3.12 and 3.13, the answer is right, whichever of
    the serialization and the walk gives it."""

    def check() -> None:
        edge = _shallowest_depth_too_deep_to_serialize()
        assert not _serializes(_nested("ok", edge))
        assert _serializes(_nested("ok", edge - 1))
        for depth in (*range(edge - 3, edge + 4), *range(9_996, 10_001)):
            for leaf, expected in ((SUR, True), ("ok", False)):
                assert holds_lone_surrogate(_nested(leaf, depth)) is expected, (depth, leaf)

    _in_a_thread_with_a_fixed_stack(check)


def _spine(kind: str, depth: int) -> object:
    """A value nested `depth` deep holding no string but dict keys `"k"`: lists, dicts
    (`{"k": ...}`), or the two alternating."""
    deep: object = 0
    for level in range(depth):
        as_dict = kind == "dict" or (kind == "mixed" and level % 2 == 1)
        deep = {"k": deep} if as_dict else [deep]
    return deep


# Where the lone surrogate sits beside a spine too deep to serialize. Each shape is a
# place the walk must reach: a dict key, a dict value, a list's second item, a list's
# first item, and a string after a clean one (whichever end the walk starts from, a
# clean string comes first, so an answer decided by the first string is wrong).
_WALK_SHAPES = {
    "dict_key_over_a_dict_spine": lambda text, depth: {text: _spine("dict", depth)},
    "dict_value_beside_a_mixed_spine": lambda text, depth: {
        "spine": _spine("mixed", depth),
        "leaf": text,
    },
    "second_list_item_after_a_list_spine": lambda text, depth: [_spine("list", depth), text],
    "first_list_item_before_a_mixed_spine": lambda text, depth: [text, _spine("mixed", depth)],
    "between_clean_strings": lambda text, depth: ["ok", _spine("list", depth), text, "ok"],
}


@pytest.mark.parametrize("shape", _WALK_SHAPES.values(), ids=_WALK_SHAPES.keys())
def test_the_walk_finds_a_lone_surrogate_wherever_it_sits(shape):
    """Past the depth `json.dumps` refuses, the walk answers for every shape: True with
    a lone surrogate, False for the same value with clean text in its place. The value
    is asserted unserializable first, so the answer is the walk's."""

    def check() -> None:
        depth = 2 * _shallowest_depth_too_deep_to_serialize()
        for text, expected in ((SUR, True), ("clean", False)):
            value = shape(text, depth)
            with pytest.raises(RecursionError):
                json.dumps(value, ensure_ascii=False)
            assert holds_lone_surrogate(value) is expected, text

    _in_a_thread_with_a_fixed_stack(check)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    s: str = ""


def _open_app(*, refuse: bool = True) -> FastAPI:
    """Routes whose types accept a lone surrogate: a plain str, a free-form mapping,
    Any, a raw `Request`, plus routes that take no body, a form, and a query. Its limit
    is a large-JSON route's (issue #1484): the cost tests send bodies of about 1 MB,
    which the 256 KiB default would refuse before the scan they measure."""
    app = FastAPI()
    install_validation_errors(
        app,
        max_body_bytes=DEFAULT_MAX_REQUEST_BODY_BYTES + LARGE_JSON_BODY_BYTES,
        refuse_lone_surrogates=refuse,
    )

    @app.post("/str")
    async def plain(body: _Strict):
        return {"len": len(body.s)}

    @app.post("/map")
    async def mapping(body: dict[str, str]):
        return {"keys": len(body)}

    @app.post("/any")
    async def anything(body: Any = Body(...)):
        return {"ok": True}

    @app.post("/raw")
    async def raw(request: Request):
        return {"length": len(await request.body())}

    @app.post("/nobody")
    async def nobody():
        return {"ok": True}

    @app.post("/form")
    async def form(field: str = Form(...), upload: UploadFile = File(...)):
        return {"field": field, "filename": upload.filename}

    @app.post("/urlencoded")
    async def urlencoded(field: str = Form(...)):
        return {"has_surrogate": holds_lone_surrogate(field)}

    @app.get("/q/{item}")
    async def query(item: str, q: str = "", request: Request = None):  # type: ignore[assignment]
        texts = [item, q, request.headers.get("x-probe", ""), request.cookies.get("c", "")]
        return {"has_surrogate": holds_lone_surrogate(texts)}

    def deny():
        raise HTTPException(status_code=401, detail="Not authenticated")

    @app.post("/guarded", dependencies=[Depends(deny)])
    async def guarded(body: _Strict):
        return {"ok": True}

    return app


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/str", {"s": "a" + SUR}),
        ("/map", {"k": "v" + SUR}),
        ("/map", {"k" + LOW: "v"}),
        ("/any", {"a": [{"b": SUR}]}),
        ("/raw", [SUR, "ok", LOW]),
    ],
    ids=["plain_str", "mapping_value", "mapping_key", "any_nested", "raw_request_body"],
)
async def test_a_lone_surrogate_anywhere_in_a_json_body_is_the_one_item(path, body):
    async with _client(_open_app()) as client:
        resp = await client.post(path, content=_esc(body), headers=_JSON)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": ONE_ITEM}


async def test_the_answer_is_these_exact_bytes():
    async with _client(_open_app()) as client:
        resp = await client.post("/str", content=_esc({"s": SUR}), headers=_JSON)
    assert resp.content == (
        b'{"detail":[{"type":"string_unicode","loc":["body"],"msg":"Input should be a valid '
        b'string, unable to parse raw data as a unicode string"}]}'
    )
    assert len(resp.content) == 138
    assert resp.headers["content-type"] == "application/json"


@pytest.mark.parametrize(
    "content_type",
    [
        "application/json",
        "application/json; charset=utf-8",
        "Application/JSON",
        "application/problem+json",
        "application/vnd.herd.v1+json",
    ],
)
async def test_every_json_content_type_is_scanned(content_type):
    async with _client(_open_app()) as client:
        resp = await client.post(
            "/raw", content=_esc([SUR]), headers={"content-type": content_type}
        )
    assert (resp.status_code, resp.json()) == (422, {"detail": ONE_ITEM})


@pytest.mark.parametrize(
    "headers",
    [
        {"content-type": "text/plain"},
        {"content-type": "application/x-www-form-urlencoded"},
        {"content-type": "application/octet-stream"},
        {"content-type": "application/jsonl"},
        {"content-type": "text/json"},
        {},
    ],
    ids=["text_plain", "urlencoded", "octet_stream", "jsonl", "text_json", "none"],
)
async def test_a_body_fastapi_does_not_parse_as_json_is_not_scanned(headers):
    """FastAPI parses a body as JSON only for `application/json` or an
    `application/*+json` subtype (and, with `strict_content_type` on, not with no
    content type at all); any other body reaches the route as it was sent."""
    body = _esc([SUR])
    async with _client(_open_app()) as client:
        resp = await client.post("/raw", content=body, headers=headers)
    assert (resp.status_code, resp.json()) == (200, {"length": len(body)})


async def test_without_the_check_those_bodies_reach_the_route():
    """The check is what refuses them: each type accepts a lone surrogate (mutation
    proof for the middleware)."""
    async with _client(_open_app(refuse=False)) as client:
        assert (await client.post("/str", content=_esc({"s": SUR}), headers=_JSON)).json() == {
            "len": 1
        }
        resp = await client.post("/map", content=_esc({"k" + LOW: "v"}), headers=_JSON)
        assert resp.json() == {"keys": 1}


@pytest.mark.parametrize(
    "body",
    [
        {"s": PAIR},
        {"s": "café 日本 한 \x00"},
        {"s": "\\ud800"},  # the six characters, not an escape
    ],
    ids=["surrogate_pair_escape", "non_ascii_and_nul", "escaped_backslash"],
)
async def test_honest_text_is_accepted(body):
    async with _client(_open_app()) as client:
        resp = await client.post("/str", content=_esc(body), headers=_JSON)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"len": len(body["s"])}


async def test_a_body_that_is_not_json_but_holds_a_surrogate_escape_is_the_one_item():
    """By decision (round 4): the check never parses, so a malformed body holding a
    surrogate escape gets this 422 instead of the route's own JSON error; a malformed
    body without one still gets FastAPI's `json_invalid`."""
    async with _client(_open_app()) as client:
        refused = await client.post("/str", content=b'{"s": "\\ud800', headers=_JSON)
        malformed = await client.post("/str", content=b'{"s": "x', headers=_JSON)
    assert (refused.status_code, refused.json()) == (422, {"detail": ONE_ITEM})
    assert malformed.json()["detail"][0]["type"] == "json_invalid"


async def test_a_route_that_reads_no_body_and_an_unknown_route_are_unchanged():
    async with _client(_open_app()) as client:
        nobody = await client.post("/nobody", content=_esc({"a": SUR}), headers=_JSON)
        unknown = await client.post("/missing", content=_esc({"a": SUR}), headers=_JSON)
        wrong_method = await client.put("/str", content=_esc({"s": SUR}), headers=_JSON)
    assert (nobody.status_code, unknown.status_code, wrong_method.status_code) == (200, 404, 405)


async def test_the_refusal_comes_before_a_dependency_as_a_malformed_body_does():
    """FastAPI reads and parses the body before it runs a route's dependencies, so a
    body that is not JSON is a 422 before authentication; the surrogate check runs at
    that read, so it is the same."""
    async with _client(_open_app()) as client:
        malformed = await client.post("/guarded", content=b'{"s": ', headers=_JSON)
        surrogate = await client.post("/guarded", content=_esc({"s": SUR}), headers=_JSON)
        honest = await client.post("/guarded", content=_esc({"s": "x"}), headers=_JSON)
    assert (malformed.status_code, surrogate.status_code, honest.status_code) == (422, 422, 401)


async def test_a_multipart_body_is_passed_through_and_cannot_carry_a_lone_surrogate():
    """Starlette decodes a multipart field strictly (a file name falls back to Latin-1),
    so a surrogate written as raw bytes never becomes one; an escape stays text."""
    raw_bytes = "x\ud800".encode("utf-8", "surrogatepass")
    boundary = b"b0undary"
    parts = [
        b"--" + boundary,
        b'Content-Disposition: form-data; name="field"',
        b"",
        b"\\ud800 as text",
        b"--" + boundary,
        b'Content-Disposition: form-data; name="upload"; filename="f' + raw_bytes + b'.txt"',
        b"Content-Type: text/plain",
        b"",
        b'{"a": "\\ud800"}',
        b"--" + boundary + b"--",
        b"",
    ]
    headers = {"content-type": "multipart/form-data; boundary=" + boundary.decode()}
    async with _client(_open_app()) as client:
        resp = await client.post("/form", content=b"\r\n".join(parts), headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["field"] == "\\ud800 as text"
    assert not holds_lone_surrogate(resp.json()["filename"])


async def test_a_query_path_header_cookie_and_urlencoded_form_cannot_carry_one():
    """Percent-decoding replaces an invalid UTF-8 sequence, and headers and cookies are
    Latin-1, so none of these can hold a lone surrogate."""
    async with _client(_open_app()) as client:
        query = await client.get(
            "/q/a%ED%A0%80b?q=%ED%A0%80",
            headers={"x-probe": b"\xed\xa0\x80", "cookie": 'c="\\355\\240\\200"'},
        )
        form = await client.post(
            "/urlencoded",
            content=b"field=%ED%A0%80",
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
    assert query.json() == {"has_surrogate": False}
    assert form.json() == {"has_surrogate": False}


async def _drive(app, messages: list[dict], headers: list | None = None) -> list[dict]:
    """Run the middleware around `app` with a scripted `receive`; return what was sent."""
    sent: list[dict] = []
    queue = list(messages)

    async def receive():
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    if headers is None:
        headers = [(b"content-type", b"application/json")]
    scope = {"type": "http", "method": "POST", "path": "/", "headers": headers}
    await RefuseLoneSurrogates(app)(scope, receive, send)
    return sent


async def test_a_body_split_across_messages_is_checked_whole():
    """An escape cut between two `http.request` messages is still found."""
    seen = {}

    async def app(scope, receive, send):
        try:
            await receive()
        except HTTPException as exc:
            seen["detail"] = exc.detail

    await _drive(
        app,
        [
            {"type": "http.request", "body": b'{"a": "x\\ud8', "more_body": True},
            {"type": "http.request", "body": b'00"}', "more_body": False},
        ],
    )
    assert seen["detail"] == ONE_ITEM


async def test_a_clean_body_is_handed_on_as_one_message_and_later_reads_pass_through():
    got = []

    async def app(scope, receive, send):
        got.append(await receive())
        got.append(await receive())

    await _drive(
        app,
        [
            {"type": "http.request", "body": b'{"a": ', "more_body": True},
            {"type": "http.request", "body": b'"b"}', "more_body": False},
        ],
    )
    assert got == [
        {"type": "http.request", "body": b'{"a": "b"}', "more_body": False},
        {"type": "http.disconnect"},
    ]


async def test_a_read_after_the_response_started_is_not_refused():
    """Starlette's disconnect listener can make the first read after a route that never
    read its body has started answering; raising then would break that response."""
    got = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        got.append(await receive())
        await send({"type": "http.response.body", "body": b""})

    sent = await _drive(app, [{"type": "http.request", "body": _esc({"a": SUR})}])
    assert got[0]["body"] == _esc({"a": SUR})
    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]


@pytest.mark.parametrize(
    "content_type",
    [
        b"multipart/form-data; boundary=b",
        b"Multipart/Form-Data; boundary=b",
        b"text/plain",
        b"application/x-www-form-urlencoded",
        b"application/octet-stream",
        None,
    ],
    ids=["multipart", "multipart_mixed_case", "text_plain", "urlencoded", "octet_stream", "none"],
)
async def test_a_body_not_parsed_as_json_is_handed_on_as_it_arrives_unread(content_type):
    """Chunk by chunk, as the server sent it: never buffered whole, never refused."""
    got = []
    chunks = [
        {"type": "http.request", "body": b'["\\ud800",', "more_body": True},
        {"type": "http.request", "body": b'"\\udc00"]', "more_body": False},
    ]

    async def app(scope, receive, send):
        got.append(await receive())
        got.append(await receive())

    headers = [] if content_type is None else [(b"content-type", content_type)]
    await _drive(app, list(chunks), headers=headers)
    assert got == chunks


async def test_a_disconnect_while_reading_is_handed_on():
    got = []

    async def app(scope, receive, send):
        got.append(await receive())

    await _drive(app, [{"type": "http.request", "body": b"{", "more_body": True}])
    assert got == [{"type": "http.disconnect"}]


async def test_a_websocket_or_lifespan_scope_is_passed_through_untouched():
    calls = []

    async def app(scope, receive, send):
        calls.append(receive)

    async def receive():
        return {"type": "lifespan.startup"}

    await RefuseLoneSurrogates(app)({"type": "lifespan"}, receive, None)
    assert calls == [receive]


def test_install_adds_the_check_unless_told_not_to():
    def middleware(app):
        return [m.cls for m in app.user_middleware]

    assert middleware(_open_app()) == [LimitRequestBody, RefuseLoneSurrogates]
    assert middleware(_open_app(refuse=False)) == [LimitRequestBody]


class _Logger(BaseHTTPMiddleware):
    """Stands in for herd_common.logging.RequestLoggingMiddleware, a BaseHTTPMiddleware,
    which runs the `receive` it hands on in a task group."""

    async def dispatch(self, request, call_next):
        return await call_next(request)


@pytest.mark.parametrize("order", ["logger_first", "logger_after"])
async def test_the_refusal_survives_a_base_http_middleware_in_either_order(order):
    """Installed outermost, the refusal reached FastAPI's body reader inside an
    ExceptionGroup and became 400 `There was an error parsing the body`."""
    app = FastAPI()
    if order == "logger_first":
        app.add_middleware(_Logger)
    install_validation_errors(app, max_body_bytes=DEFAULT_MAX_REQUEST_BODY_BYTES)
    if order == "logger_after":
        app.add_middleware(_Logger)

    @app.post("/m")
    async def m(body: dict[str, str]):
        return body

    async with _client(app) as client:
        refused = await client.post("/m", content=_esc({"k": SUR}), headers=_JSON)
        honest = await client.post("/m", content=_esc({"k": PAIR}), headers=_JSON)
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == ONE_ITEM
    assert honest.json() == {"k": PAIR}
    assert [m.cls for m in app.user_middleware][-1] is RefuseLoneSurrogates


async def test_install_after_the_app_started_is_refused():
    app = _open_app(refuse=False)
    async with _client(app) as client:
        await client.post("/nobody")
    with pytest.raises(RuntimeError):
        install_validation_errors(app, max_body_bytes=DEFAULT_MAX_REQUEST_BODY_BYTES)


# -- The cost: one scan of the raw bytes (round 4 of the #1456 review) ----------------
#
# Every time is CPU time read through `tests/_cost.py` (#1477), and every time bound is
# relative, with margin over the worst measurement, and re-measured once before it
# fails. Bounds: the escape-heavy and UTF-16 scans against themselves at 4 and 16 times
# the size (linear work); the structural scan and the parsed-value check against the
# parse they stand beside; a refused request against the same request without the
# check. The escape-heavy, UTF-16, and no-marker bodies are also held to a frozen
# budget of C passes (a constant factor, `_scan_cost_budget`), by call counts that read
# no clock (`call_profile` in `tests/_cost.py`, `_within_budget` below, #1512).
#
# Every measured figure below is a CPU-time ratio, one attempt with no re-measure, from
# the #1477 measurements, sources (a) to (c), and the #1492 ones, sources (d) and (e):
# (a) the development host, AMD Threadripper PRO 5955WX, the builder's runs: at least
#     50 rounds of every bound in each of unpinned, `taskset -c 0`, pinned beside CPU
#     hogs, and under coverage;
# (b) the reviewer's runs of these tests on the same host, 215 in the first round and
#     120 in the second, under concurrent load: unpinned, pinned beside two hogs, under
#     coverage pinned beside a hog, and beside a spinning or memory-bound process on the
#     SMT sibling core;
# (c) GitHub runner run 44692177551, ubuntu-latest, 4 CPUs: 20 rounds of every bound on
#     Intel Xeon 6975P-C unpinned and under `taskset -c 0`, and 20 on AMD EPYC 9V74 under
#     coverage. The same run's 150 test reruns (50 per mode) passed and also landed on
#     AMD EPYC 7763 and Intel Xeon Platinum 8573C, for which no ratios were printed.
# (d) #1492, the development host (AMD Threadripper PRO 5955WX), every run pinned with
#     `taskset -c 0`, 20 runs per interpreter build: Python 3.12.3 (the Ubuntu distro
#     build, GCC), 3.13.12 and 3.14.3 (deadsnakes, GCC), and the python-build-standalone
#     builds uv installs, 3.12.12, 3.12.16, 3.13.18, and 3.14.0 (Clang, PGO, LTO, BOLT);
#     and 20 runs beside two CPU hogs on core 0 on 3.12.3 and on 3.12.16.
# (e) #1499 (review and fix round of #1492), the same host: the review's 30 runs in each
#     of unpinned, pinned, pinned beside two hogs, and under coverage on 3.12.3 and
#     3.12.16; the fix round's 30 runs in each of those modes on 3.12.3, 3.12.16, and
#     3.13.18 and 10 pinned runs on each of the other four builds of (d), with the
#     budget and bodies below. Figures from (e) are the value `cpu_ratio` returned (one
#     re-measure when over a bound).

_MB = 1 << 20
# Each fourfold step in size may cost at most this many times the one before: linear
# work costs about 4, a dominant quadratic about 16 (`tests/_cost.py` says what else it
# does and does not catch).
_GROWTH_BOUND = 8.0


def _fill(unit: str, head: str, tail: str, size: int = _MB) -> bytes:
    """`unit` repeated to about `size` bytes of UTF-8 between `head` and `tail`."""
    room = size - len(head.encode()) - len(tail.encode())
    return (head + unit * (room // len(unit.encode())) + tail).encode()


def _fill16(unit: str, head: str, tail: str, size: int = _MB) -> bytes:
    """`_fill` as UTF-16-LE with no BOM, which `json.loads` also reads; BMP text only."""
    room = size - 2 * (len(head) + len(tail))
    return (head + unit * (room // (2 * len(unit))) + tail).encode("utf-16-le")


def _peak(fn) -> int:
    """Peak bytes allocated while `fn` runs, as tracemalloc sees it."""
    import tracemalloc

    tracemalloc.start()
    try:
        fn()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


_LONE_TEXT = '"\\ud800"'
_BS = "\\"
# Structural bodies, a lone surrogate at the end: millions of elements, cheap to scan.
_STRUCTURAL = {
    "chain900": lambda: _fill("[" * 900 + "]" * 900 + ",", '{"name":"a","z":[', _LONE_TEXT + "]}"),
    "empty_lists": lambda: _fill("[],", '{"name":"a","z":[', _LONE_TEXT + "]}"),
    "triples": lambda: _fill("[[[]]],", '{"name":"a","z":[', _LONE_TEXT + "]}"),
    "nested_dicts": lambda: _fill('{"a":{"b":1}},', "[", _LONE_TEXT + "]"),
}
# Escape-heavy string bodies, the scan's own worst: json.loads decodes them fast. The
# last two take the scan's other full paths: Korean text, whose UTF-8 holds a 0xED
# byte in most characters, so the scan searches for a raw surrogate and then runs the
# escape passes; and lone high escapes, which the scan refuses at the first one, after
# its copies. Each takes the body's size, so the cost test can grow it.
_ESCAPE_HEAVY = {
    "pairs": lambda size=_MB: _fill(_BS + "ud83d" + _BS + "ude00", '{"name":"', '"}', size),
    "pairs_upper_then_low": lambda size=_MB: _fill(
        _BS + "uD83D" + _BS + "uDE00", '{"name":"', _BS + 'udc00"}', size
    ),
    "backslash_pairs_then_low": lambda size=_MB: _fill(_BS * 2, '{"name":"', _BS + 'udc00"}', size),
    "u0041_then_low": lambda size=_MB: _fill(_BS + "u0041", '{"name":"', _BS + 'udc00"}', size),
    "four_backslashes_and_text": lambda size=_MB: _fill(_BS * 4 + "ude00", '{"name":"', '"}', size),
    "korean_text": lambda size=_MB: _fill("한국어 텍스트 ", '{"name":"', '"}', size),
    "lone_highs": lambda size=_MB: _fill(_BS + "ud800 ", '{"name":"', '"}', size),
}
# A UTF-16 body: CJK text and escaped pairs, which the scan decodes, searches for a raw
# lone surrogate, encodes as UTF-8, and gives the escape passes, with no early exit.
_UTF16 = {
    "cjk_and_pairs": lambda size=_MB: _fill16(
        "日本" + _BS + "ud83d" + _BS + "ude00", '{"name":"', '"}', size
    ),
}
# The constant-factor budget (#1492): the C passes the scan of a body was made of when
# #1492 measured it (OPS-VALID-8), the same calls in the same order with the same early
# exits, frozen here. It does not follow the scan: a cheaper scan leaves it alone, and
# it changes only when a change to the scan makes a call, runs a pattern, or takes a
# step it does not, as a reviewed decision. Its patterns are copied, not imported, so
# its answer, which the tests compare with the scan's, does not come from the scan's
# own code, and `test_the_scans_patterns_are_the_budgets_copies` pins each copy equal
# to the scan's pattern. It leaves out
# `json.detect_encoding`, a constant cost (it reads at most four bytes); the caller
# passes the encoding instead, and `_within_budget` allows the scan that one call.
# Until #1512 the scan was held to it by a CPU-time ratio under 1.5, whose true value
# is 1.00 (the two make the same C calls), so the bound read noise: a shared CI runner
# measured 1.548 and 1.524 on 2026-11-21 with no change to the scan. Since #1512 the two
# are compared by `call_profile` counts (`tests/_cost.py`), which read no clock.
_BUDGET_RAW_SURROGATE_BYTES = re.compile(rb"\xed[\xa0-\xbf]")
_BUDGET_LONE_SURROGATE = re.compile("[\ud800-\udfff]")
_BUDGET_HIGH_NOT_PAIRED = re.compile(rb"\\ud[89ab][0-9a-f]{2}(?!\\ud[c-f][0-9a-f]{2})")
_BUDGET_LOW_ESCAPES = (b"\\udc", b"\\udd", b"\\ude", b"\\udf")
_BUDGET_HIGH_ESCAPES = (b"\\ud8", b"\\ud9", b"\\uda", b"\\udb")


def _budget_escape_passes(text: bytes) -> bool:
    if b"\\\\" in text:
        text = text.replace(b"\\\\", b"_")
    text = text.lower()
    if _BUDGET_HIGH_NOT_PAIRED.search(text):
        return True
    lows = sum(text.count(low) for low in _BUDGET_LOW_ESCAPES)
    return lows > 0 and lows > sum(text.count(high) for high in _BUDGET_HIGH_ESCAPES)


def _scan_cost_budget(body: bytes, encoding: str = "utf-8") -> bool:
    """The C passes budgeted for the scan of `body`, whose encoding the caller names.

    It returns the scan's answer on the cost bodies, which the tests assert: that pins
    that the budget takes the same branches, so does comparable work, on those bodies;
    it says nothing about the scan's answers elsewhere, which the scan's own tests pin.
    """
    if encoding == "utf-8":
        if b"\\u" not in body and b"\xed" not in body:
            return False
        if _BUDGET_RAW_SURROGATE_BYTES.search(body):
            return True
        return _budget_escape_passes(body)
    text = body.decode(encoding, "surrogatepass")
    if _BUDGET_LONE_SURROGATE.search(text):
        return True
    return _budget_escape_passes(text.encode("utf-8"))


# The scan's Python functions under the names of the budget's that stand for them. A
# helper of the scan renamed, split, or added is a name the budget never starts, so it
# fails loudly until it is mapped here as a reviewed decision. Names are compared only
# for functions in each side's home (`call_profile`), whose calls and steps are counted.
_BUDGET_NAMES = {
    "_raw_text_holds_a_lone_surrogate": "_scan_cost_budget",
    "_escapes_hold_a_lone_surrogate": "_budget_escape_passes",
}
# Python functions outside a profile's home, whose C calls and steps are not counted,
# are compared by code object, one entry per start: a function of another name, or of
# the same name defined anywhere else, is a different code object. The budget may start
# only `_BUDGET_OUTSIDE_STARTS`: the codec's Python wrapper that `bytes.decode` starts
# for "utf-16-le" (CPython has no C fast path for that name), once on the UTF-16 body.
# The scan may start only what the budget's profile of the same body started, plus
# `_SCAN_ONLY_OUTSIDE_STARTS`, the one call the budget leaves out.
_BUDGET_OUTSIDE_STARTS = (encodings.utf_16_le.decode.__code__,)
_SCAN_ONLY_OUTSIDE_STARTS = (json.detect_encoding.__code__,)
# How many more Python steps (`call_profile`: lines, jumps, generator resumes, counted
# in the profiled function's package) the scan may take than the budget on the same
# body, by encoding. Measured unmutated: exactly 1 more on every UTF-8 body (the scan's
# `json.detect_encoding` line) and 2 more on the UTF-16 body (that line and its `try`),
# the same counts on Python 3.12.3, 3.12.12, 3.13.12, 3.14.0, and 3.14.3. A count does
# not vary from run to run, so the allowance is the measured difference with no margin:
# one more line on the scan's path, or one more iteration of any Python loop in it,
# fails.
_STEP_ALLOWANCE = {"utf-8": 1, "utf-16-le": 2}

# The scan of every escape-heavy, UTF-16, and no-marker body is held to the budget by
# `_within_budget` and `test_the_scans_patterns_are_the_budgets_copies`: counts, no
# clock, the same counts on Python 3.12.3, 3.12.12, 3.13.12, 3.14.0, and 3.14.3, plain
# and under `coverage run` (#1512). Unmutated, the scan's C calls and regex calls (by
# method, pattern, and flags) equal the budget's on all 11 bodies, its functions in
# `herd_common` are the budget's under `_BUDGET_NAMES`, outside `herd_common` it starts
# `json.detect_encoding` once plus what the budget starts outside `tests/` (the UTF-16
# codec's Python decode wrapper, on the UTF-16 body only), and its steps are the
# budget's plus `_STEP_ALLOWANCE` and the same at 256 KiB and 1 MB. What it catches,
# from one run of each mutation of the product scan: the tests on 3.12.3, and the check
# alone on 3.12.12 and 3.14.0, or for the pattern-count and outside-start mutations the
# tests on 3.12.12 and 3.14.3 (the counts are exact, so one run decides; E is the 7
# escape-heavy bodies, U the UTF-16 body, N the 3 no-marker bodies):
# - by calls, on E and U: the escape passes run twice or three times, a `bytes.lower`
#   run twice in place, a Python callback per `\u` escape, a loop of `bytes.find` per
#   backslash, `findall` in place of `search`, a quadratic scan that counts each 4 KiB
#   prefix (in the test the growth bound, checked first, fails it), and the helper
#   moved to another module of `herd_common` with three more regex passes; a loop of
#   `bytes.find` per 0xED byte fails E (its first `find` is a call the budget never
#   makes); the early exit removed fails N;
# - by steps: a Python loop per backslash with no call in it, on several lines or as a
#   comprehension on one (E and U), a loop over the decoded UTF-16 text (U), 1,000
#   `in` scans in a loop and a counting loop of 200,000 iterations (E and U), a loop
#   over the body that stops after 65,536 bytes (all 11), and one more line on the
#   scan's path, such as a third `in` search on a line of its own (every body that runs
#   the line);
# - by pattern: a regex rewritten as an alternation of itself (its search 1.92 times as
#   costly on `pairs`, one pinned measurement on 3.12.3), and a new costlier pattern
#   used in place of `_HIGH_NOT_PAIRED` (E and U); by its count, `_HIGH_NOT_PAIRED`
#   searched in place of `_RAW_SURROGATE_BYTES` (6 of E: the same number of regex
#   calls, 1.6 times the CPU time on `pairs`, pinned on 3.12.3, fastest of five calls,
#   as for every figure in the list below; `lone_highs` returns at that search,
#   cheaper, and U does not run it);
# - by a start outside `herd_common`: the escape passes moved to a top-level module
#   outside the package under their own name, with three more regex passes (E and U),
#   a stand-in `detect_encoding` outside the package that runs 1,000 `in` scans (all
#   11), a function outside it named `_raw_text_holds_a_lone_surrogate` called from the
#   scan (E), and a bytes-like object outside it whose Python `__buffer__` runs when
#   `bytes.count` reads it, a C call calling back into Python (6 of E and U).
# The helper moved unchanged to another module of `herd_common`, and a scan made
# cheaper (one low escape dropped from the counts), pass every body. A helper renamed
# or split fails loudly, naming the function the budget never starts, until it is
# mapped in `_BUDGET_NAMES`. What still passes the counts (the list found by attacking
# this check):
# - operators added to a line the scan already runs (`in`, `==`, slicing, `+`): a
#   third `in` search on the early exit's own line passes every body; so does an
#   operator there that drives work built before the call: `True in G`, `G` a
#   module-level `map(operator.contains, ...)` over a cycle of 1,000 substrings, runs
#   1,000 C searches of the body, one C function calling another (14 times the scan's
#   CPU time on `pairs`), and `0 in GEN`, `GEN` a generator outside `herd_common`
#   started before the call, whose resumes are not counted, ran 1,000 `in` scans (13.5
#   times); a `for` loop resumes it the same way, while `next` or `send` is a C call
#   the budget never makes;
# - more work inside a call the budget makes as often, with the same pattern: a larger
#   argument (searching `body + body` passes 10 bodies; the memory bound catches it on
#   `lone_highs`), another substring, codec, or error handler;
# - a slowdown on an input none of the 11 bodies exercises;
# - work outside the one call: the scan called more than once by its caller, work
#   handed to a thread already running, garbage left for the collector (off during the
#   profile);
# - the work inside `json.detect_encoding`, the one call the scan makes beyond the
#   budget's, and inside the UTF-16 codec's Python decode wrapper, which both sides
#   start: they run outside both homes, so only their starts are counted (today the
#   first reads at most four bytes and the second is the one C decode both sides pay).
# The growth bound and the memory bounds stay.


def _where(code) -> str:
    return f"{code.co_qualname} ({code.co_filename}:{code.co_firstlineno})"


def _starts_beyond(starts: tuple, allowed: tuple) -> list[str]:
    """Each of `starts` (code objects) that `allowed` does not cover, by identity: each
    entry of `allowed` covers one start of that very code object."""
    left = list(allowed)
    beyond = []
    for code in starts:
        index = next((i for i, entry in enumerate(left) if entry is code), None)
        if index is None:
            beyond.append(_where(code))
        else:
            del left[index]
    return beyond


def _within_budget(make, encoding: str = "utf-8") -> tuple[CallProfile, CallProfile]:
    """Hold the scan of `make()` (1 MB) to `_scan_cost_budget` of it, by call counts.

    Fails, with both sides' counts in the message, when:
    - either profile lacks exactly one start of its own entry function, or the scan's
      profile holds no CALL event at all (every path of the scan calls
      `json.detect_encoding`), or the budget makes C calls and the scan none, so a
      profile that saw nothing cannot pass;
    - the budget starts a Python function outside its home beyond
      `_BUDGET_OUTSIDE_STARTS`, or the scan (at either size) one beyond what the
      budget's profile started plus `_SCAN_ONLY_OUTSIDE_STARTS`, compared by code
      object, one entry per start (outside the home, a name proves nothing);
    - the scan runs a regex whose pattern and flags the budget does not run, or runs
      any (method, pattern, flags) more times than the budget does, so a pattern run in
      place of another fails even when the number of regex calls is unchanged;
    - the scan calls any C callable more times than the budget does (one the budget
      never calls counts as zero), or starts any Python function in its home more times
      than the budget does (its own functions under `_BUDGET_NAMES`);
    - the scan takes more Python steps than the budget's on the same body plus
      `_STEP_ALLOWANCE` for its encoding, or more steps at 1 MB than at a quarter of
      that.
    Returns (scan, budget)."""
    body = make()
    scan = call_profile(_raw_text_holds_a_lone_surrogate, body)
    budget = call_profile(_scan_cost_budget, body, encoding)
    quarter = call_profile(_raw_text_holds_a_lone_surrogate, make(_MB // 4))
    scan_python: Counter[str] = Counter()
    for name, count in scan.python_calls.items():
        scan_python[_BUDGET_NAMES.get(name, name)] += count
    over_c = {k: (v, budget.c_calls[k]) for k, v in scan.c_calls.items() if v > budget.c_calls[k]}
    over_python = {
        k: (v, budget.python_calls[k]) for k, v in scan_python.items() if v > budget.python_calls[k]
    }
    over_patterns = {
        k: (v, budget.patterns[k]) for k, v in scan.patterns.items() if v > budget.patterns[k]
    }
    allowance = _STEP_ALLOWANCE[encoding]
    report = (
        f"over the budget, (scan, budget): C {over_c}, Python {over_python}, "
        f"regex {over_patterns}; "
        f"scan C calls {dict(sorted(scan.c_calls.items()))}, "
        f"budget's {dict(sorted(budget.c_calls.items()))}; "
        f"scan Python calls {dict(sorted(scan_python.items()))}, "
        f"budget's {dict(sorted(budget.python_calls.items()))}; "
        f"steps: scan {scan.steps}, budget {budget.steps} (allowance {allowance}), "
        f"scan at {_MB // 4} bytes {quarter.steps}; "
        f"CALL events: scan {scan.call_events}, budget {budget.call_events}"
    )
    if not scan_python["_scan_cost_budget"] == budget.python_calls["_scan_cost_budget"] == 1:
        pytest.fail(f"a profile did not see its entry function start once: {report}")
    if scan.call_events == 0 or (budget.c_calls and not scan.c_calls):
        pytest.fail(f"the scan's profile saw no calls: {report}")
    scan_may_start = budget.outside_starts + _SCAN_ONLY_OUTSIDE_STARTS
    for side, profile, allowed in (
        ("budget", budget, _BUDGET_OUTSIDE_STARTS),
        ("scan", scan, scan_may_start),
        ("quarter-size scan", quarter, scan_may_start),
    ):
        beyond = _starts_beyond(profile.outside_starts, allowed)
        if beyond:
            pytest.fail(
                f"the {side} started Python code outside its home beyond what it may "
                f"start (its calls and steps are not counted): {beyond}; "
                f"it may start: {[_where(code) for code in allowed]}"
            )
    new_patterns = sorted((k for k in over_patterns if not budget.patterns[k]), key=repr)
    if new_patterns:
        pytest.fail(
            "pattern changed: measure the new pattern and update the budget copy; "
            f"the scan ran {new_patterns}, "
            f"the budget runs {sorted(budget.patterns, key=repr)}"
        )
    if over_c or over_python or over_patterns:
        pytest.fail(report)
    if scan.steps > budget.steps + allowance or scan.steps > quarter.steps:
        pytest.fail(report)
    return scan, budget


def test_the_scans_patterns_are_the_budgets_copies():
    """Each regex the scan runs is the budget's copy, pattern text and flags (#1512).

    The call counts see one `Pattern.search` whatever the pattern costs, so a costlier
    pattern under the same name would pass them; this pins the named patterns, and
    `_within_budget` fails a pattern the budget never runs, or one run more times than
    the budget runs it (one of the scan's patterns run in place of another). Changing a
    pattern is a reviewed decision: measure the new one and update the budget's copy."""
    import herd_common.validation_errors as scan_module

    copies = {
        "_RAW_SURROGATE_BYTES": _BUDGET_RAW_SURROGATE_BYTES,
        "_LONE_SURROGATE": _BUDGET_LONE_SURROGATE,
        "_HIGH_NOT_PAIRED": _BUDGET_HIGH_NOT_PAIRED,
    }
    for name, copy in copies.items():
        pattern = getattr(scan_module, name)
        if (pattern.pattern, pattern.flags) != (copy.pattern, copy.flags):
            pytest.fail(
                f"pattern changed: measure the new pattern and update the budget copy; "
                f"{name} is {pattern.pattern!r} (flags {pattern.flags}), "
                f"the budget's copy {copy.pattern!r} (flags {copy.flags})"
            )


@pytest.mark.parametrize("make", _STRUCTURAL.values(), ids=_STRUCTURAL.keys())
def test_a_structural_body_costs_a_small_part_of_its_parse(make):
    """The body is refused without a parse: the scan costs under a fifth of what
    `json.loads` of it costs, and its memory does not grow with the millions of
    elements (at most two copies of the bytes). The comparison with the parse is the
    property. On the costliest shapes to scan (`empty_lists`, `nested_dicts`) the ratio
    has medians of 0.04 to 0.067 and a maximum of 0.072 in sources (a) to (c), so the
    bound catches a scan about 3 to 5 times slower there (more on `chain900`): in
    source (b) a scan made 2.3 and 2.8 times slower passed and one 6.3 times slower
    failed. The ratio moves with the interpreter build, since the scan's substring
    searches cost more on python-build-standalone and the parse does not: in source (d)
    the medians on those two shapes were 0.041 to 0.075 on the GCC builds and 0.0915 to
    0.115 on the python-build-standalone ones, maximum 0.12 (3.13.18), so there the
    bound catches a scan about 1.7 to 2.2 times slower."""
    body = make()
    assert _raw_text_holds_a_lone_surrogate(body) is True
    ratio = cpu_ratio(
        lambda: _raw_text_holds_a_lone_surrogate(body), lambda: json.loads(body), bound=0.2
    )
    assert ratio < 0.2
    assert _peak(lambda: _raw_text_holds_a_lone_surrogate(body)) < 2.2 * len(body)


@pytest.mark.parametrize("shape", _ESCAPE_HEAVY)
def test_an_escape_heavy_body_costs_linear_work_in_two_copies(shape):
    """A body of nothing but escapes is the scan's worst: a few C passes (two copies, a
    search, eight counts); `korean_text` and `lone_highs` take its other full paths.
    Three bounds, none of which the others replace:

    - growth: each fourfold step in size costs at most `_GROWTH_BOUND` times the one
      before, so the cost is linear (a quadratic scan fails);
    - budget: on the 1 MB body the scan makes no C call and starts no Python function
      more times than `_scan_cost_budget` of it, runs only the budget's regex
      patterns, and takes no more Python steps than the budget plus
      `_STEP_ALLOWANCE` nor than at a quarter of the size (`_within_budget`, call
      counts, no clock); the comment above `_within_budget` says what that catches
      and what it cannot see;
    - memory: at most two copies of the bytes.

    These replaced a bound of 12 times `json.loads` of the same body (#1477), which a
    wall clock read at 18.5 on a shared CI runner, then a bound against one
    `bytes.lower` pass per shape, which every python-build-standalone 3.12 failed
    (#1492), then a CPU-time ratio under 1.5 against the budget, whose true value is
    1.00, which a shared CI runner read at 1.548 and 1.524 (#1512)."""
    make = _ESCAPE_HEAVY[shape]
    n, times, ratios = growth_ratios(
        make, _raw_text_holds_a_lone_surrogate, bound=_GROWTH_BOUND, start=64 * 1024
    )
    assert max(ratios) <= _GROWTH_BOUND, (n, times, ratios)
    body = make()
    assert _scan_cost_budget(body) is _raw_text_holds_a_lone_surrogate(body)
    _, budget = _within_budget(make)
    assert budget.c_calls["Pattern.search"] > 0, budget
    assert _peak(lambda: _raw_text_holds_a_lone_surrogate(body)) < 2.2 * len(body)


@pytest.mark.parametrize("shape", _UTF16)
def test_a_utf16_body_costs_its_decode_and_the_escape_passes(shape):
    """A UTF-16 body is decoded, searched for a raw lone surrogate, encoded as UTF-8,
    and given the escape passes. The same growth and budget bounds as the escape test;
    memory: under three times the body (2.5 measured for this one on 3.12.3, 3.12.16,
    3.13.18, and 3.14.3: the decoded text, its UTF-8 copy, and the escape passes' copy;
    OPS-VALID-8 records 4.0 for UTF-16 text outside the BMP)."""
    make = _UTF16[shape]
    body = make()
    assert json.detect_encoding(body) == "utf-16-le"
    n, times, ratios = growth_ratios(
        make, _raw_text_holds_a_lone_surrogate, bound=_GROWTH_BOUND, start=64 * 1024
    )
    assert max(ratios) <= _GROWTH_BOUND, (n, times, ratios)
    assert _raw_text_holds_a_lone_surrogate(body) is False
    assert _scan_cost_budget(body, "utf-16-le") is False
    _, budget = _within_budget(make, "utf-16-le")
    assert budget.c_calls["bytes.decode"] > 0, budget
    assert _peak(lambda: _raw_text_holds_a_lone_surrogate(body)) < 3 * len(body)


# Bodies with no surrogate marker. On each, `_scan_cost_budget` is the two `in`
# searches of the early exit, operators that make no call, so the budget's profile
# holds no C call and the scan's may hold none.
_NO_MARKER = {
    "ascii_objects": lambda size=_MB: _fill('{"name":"device-1","rack":"r1"},', "[", "0]", size),
    "cjk_text": lambda size=_MB: _fill("日本", '["', '"]', size),
    "other_escapes_only": lambda size=_MB: _fill('"' + "\\n" * 8 + '",', "[", "0]", size),
}


@pytest.mark.parametrize("shape", _NO_MARKER)
def test_a_body_with_no_surrogate_marker_is_passed_after_two_searches(shape):
    """No `\\u` and no 0xED byte: two `in` searches and no copy (the early exit).

    The budget's profile holds no C call, so the scan may make none: the full escape
    scan running instead (its regex search, its copies, its counts) fails the call
    counts, and the memory bound fails it too, since the scan then copies the body. The
    memory bound also proves the exit against a copy made without a call (a slice). The
    two `in` searches themselves are operators, not calls: a third one on a line of its
    own fails by its step (`_STEP_ALLOWANCE`), but one added to the exit's own line, or
    a costlier one, passes. Before #1512 this was a CPU-time ratio under 1.5 against
    the two searches; before that a 1x bound, which failed once on a CI runner under
    coverage read with a wall clock (0.82 ms against 0.74)."""
    make = _NO_MARKER[shape]
    body = make()
    assert _raw_text_holds_a_lone_surrogate(body) is False
    assert _scan_cost_budget(body) is False
    _, budget = _within_budget(make)
    assert budget.c_calls == Counter(), budget
    assert _peak(lambda: _raw_text_holds_a_lone_surrogate(body)) < 64 * 1024


def test_through_an_app_a_refused_structural_body_costs_less_than_without_the_check():
    """A route behind a failing dependency, with no credentials: without the check
    FastAPI parses the body and answers 401; with it the body is refused (422) after
    the scan alone, which costs less than that parse: at most 0.045 of it in sources (a)
    to (c) and at most 0.054 in sources (d) and (e) (3.13.18 under coverage), so this
    bound only catches a check that parses or walks the body."""
    import asyncio

    body = _STRUCTURAL["chain900"]()
    apps = {refuse: _open_app(refuse=refuse) for refuse in (False, True)}
    statuses: dict[bool, set[int]] = {False: set(), True: set()}

    def request(refuse: bool) -> None:
        async def send() -> None:
            async with _client(apps[refuse]) as client:
                resp = await client.post("/guarded", content=body, headers=_JSON)
                statuses[refuse].add(resp.status_code)

        asyncio.run(send())

    ratio = cpu_ratio(lambda: request(True), lambda: request(False), bound=1.0, repeats=3)
    assert (statuses[False], statuses[True]) == ({401}, {422})
    assert ratio < 1.0


def test_holds_lone_surrogate_costs_about_one_serialization():
    """The callers that test a PARSED value (the import checks, secrets' reveal,
    config's save): one serialization in C, peak memory under three times the parse's
    own, time under three times the parse's. Timed in alternating rounds with the parse,
    as now, the ratio has medians of 1.08 to 1.25 and a maximum of 1.33 in sources (a)
    to (c); timed one side after the other, as before, it reached 1.9 in the first round
    of source (b). So the bound catches a check about 2.5 times as costly, and the
    Python walk the check falls back to. In sources (d) and (e) the medians were 0.54
    (3.14.0, python-build-standalone) to 1.20, so on 3.14.0 the bound catches a check
    about 5.5 times as costly; the maximum was 1.24 pinned and 1.77 beside two CPU hogs
    (3.12.3)."""
    deep_lone = b"[" * 600 + b"0," * 300_000 + b'"\\ud800"' + b"]" * 600
    deep_pair = b"[" * 600 + b'"\\ud83d\\ude00",' + b"0," * 300_000 + b"0" + b"]" * 600
    for body, expected in ((deep_lone, True), (deep_pair, False)):
        parsed = json.loads(body)
        assert holds_lone_surrogate(parsed) is expected

        def check(parsed=parsed):
            return holds_lone_surrogate(parsed)

        def parse(body=body):
            return json.loads(body)

        assert _peak(check) < 3 * _peak(parse)
        assert cpu_ratio(check, parse, bound=3) < 3
