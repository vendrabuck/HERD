"""Tests for the herd-common ACL helper.

Covers the explicit-grant path, the reservation-owner free pass (iter-3
widening), and the closed-by-default behavior on every failure mode.
"""

import json
import uuid

import httpx
import pytest
from herd_common.acl import (
    AuthorityNotKnown,
    _explicit_acl_manage_internal,
    user_has_grant,
    user_has_manage_or_owns_active_reservation,
    user_has_manage_or_owns_active_reservation_internal,
)

ACL_URL = "http://acl"
RES_URL = "http://reservations"
INTERNAL_TOKEN = "internal-token"
USER_ID = str(uuid.uuid4())
DEVICE_ID = str(uuid.uuid4())
BEARER = "Bearer fake-jwt"


class _Resp:
    def __init__(self, status_code: int, body: dict | str | None = None):
        self.status_code = status_code
        self._body = body

    def json(self, **_kwargs):
        if isinstance(self._body, str):
            raise ValueError("not json")
        return self._body or {}

    @property
    def text(self):
        return self._body if isinstance(self._body, str) else json.dumps(self._body or {})


def _patch_http(
    monkeypatch,
    *,
    acl_response: _Resp | None = None,
    res_response: _Resp | Exception | None = None,
    acl_exception: Exception | None = None,
    res_exception: Exception | None = None,
):
    """Install a fake httpx.AsyncClient that returns/raises per-method.

    acl.py now issues both calls through herd_common.internal_client.call_service,
    which always calls client.request(method, url, ...): POST for the ACL
    check, GET for the reservations active-reservation check.
    """

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, method, url, **kwargs):
            if method == "POST":
                if acl_exception is not None:
                    raise acl_exception
                return acl_response
            if res_exception is not None:
                raise res_exception
            return res_response

    monkeypatch.setattr("herd_common.internal_client.httpx.AsyncClient", FakeClient)


@pytest.mark.asyncio
async def test_explicit_grant_returns_true(monkeypatch):
    """ACL service says allowed=True -> short-circuit, no reservation lookup needed."""
    _patch_http(monkeypatch, acl_response=_Resp(200, {"allowed": True}))
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=BEARER,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=INTERNAL_TOKEN,
    )
    assert result is True


@pytest.mark.asyncio
async def test_no_explicit_grant_falls_through_to_reservation_check(monkeypatch):
    """ACL says no, reservations service says yes -> True (the free pass)."""
    _patch_http(
        monkeypatch,
        acl_response=_Resp(200, {"allowed": False}),
        res_response=_Resp(200, {"owns_active": True}),
    )
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=BEARER,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=INTERNAL_TOKEN,
    )
    assert result is True


@pytest.mark.asyncio
async def test_no_grant_no_reservation_returns_false(monkeypatch):
    """Both gates closed -> False."""
    _patch_http(
        monkeypatch,
        acl_response=_Resp(200, {"allowed": False}),
        res_response=_Resp(200, {"owns_active": False}),
    )
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=BEARER,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=INTERNAL_TOKEN,
    )
    assert result is False


@pytest.mark.asyncio
async def test_no_bearer_token_skips_acl_check_and_tries_reservations(monkeypatch):
    """Without a bearer token, the ACL service call is skipped (no auth to forward)
    but the reservation-owner check (which uses INTERNAL_API_TOKEN) still runs.
    """
    _patch_http(monkeypatch, res_response=_Resp(200, {"owns_active": True}))
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=None,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=INTERNAL_TOKEN,
    )
    assert result is True


@pytest.mark.asyncio
async def test_acl_service_unreachable_still_tries_reservations(monkeypatch):
    """A network failure on the ACL check is not the end of the line."""
    _patch_http(
        monkeypatch,
        acl_exception=httpx.ConnectError("acl down"),
        res_response=_Resp(200, {"owns_active": True}),
    )
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=BEARER,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=INTERNAL_TOKEN,
    )
    assert result is True


@pytest.mark.asyncio
async def test_reservations_service_unreachable_returns_false(monkeypatch):
    """Both services down, no grant -> closed-by-default."""
    _patch_http(
        monkeypatch,
        acl_response=_Resp(200, {"allowed": False}),
        res_exception=httpx.ConnectError("reservations down"),
    )
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=BEARER,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=INTERNAL_TOKEN,
    )
    assert result is False


@pytest.mark.asyncio
async def test_acl_5xx_falls_through_to_reservations(monkeypatch):
    """Non-200 from ACL is treated as 'no grant', not an error to surface."""
    _patch_http(
        monkeypatch,
        acl_response=_Resp(500, {"error": "boom"}),
        res_response=_Resp(200, {"owns_active": True}),
    )
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=BEARER,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=INTERNAL_TOKEN,
    )
    assert result is True


@pytest.mark.asyncio
async def test_malformed_reservation_response_returns_false(monkeypatch):
    """ValueError on json() (non-JSON body) -> False."""
    _patch_http(
        monkeypatch,
        acl_response=_Resp(200, {"allowed": False}),
        res_response=_Resp(200, "not json"),
    )
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=BEARER,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=INTERNAL_TOKEN,
    )
    assert result is False


@pytest.mark.asyncio
async def test_malformed_acl_response_falls_through_to_reservations(monkeypatch):
    """ValueError on the ACL response json() (non-JSON body) is treated as
    'no explicit grant' (acl.py lines 51-52), so we still try the reservation
    free pass rather than erroring."""
    _patch_http(
        monkeypatch,
        acl_response=_Resp(200, "not json"),
        res_response=_Resp(200, {"owns_active": True}),
    )
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=BEARER,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=INTERNAL_TOKEN,
    )
    assert result is True


@pytest.mark.asyncio
async def test_reservations_non_200_returns_false(monkeypatch):
    """Non-200 from the reservations /internal/active endpoint (acl.py line 80)
    is treated as 'does not own', so with no ACL grant the result is False."""
    _patch_http(
        monkeypatch,
        acl_response=_Resp(200, {"allowed": False}),
        res_response=_Resp(503, {"error": "unavailable"}),
    )
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=BEARER,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=INTERNAL_TOKEN,
    )
    assert result is False


@pytest.mark.asyncio
async def test_no_internal_token_skips_reservation_lookup(monkeypatch):
    """No internal token configured -> we cannot call the reservations endpoint,
    so the reservation-owner pass returns False."""
    _patch_http(monkeypatch, acl_response=_Resp(200, {"allowed": False}))
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=BEARER,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token="",
    )
    assert result is False


# --- the internal variant: yes, no, or not known (issues #704, #2254) --------


async def _internal_check(internal_api_token: str = INTERNAL_TOKEN) -> bool:
    return await user_has_manage_or_owns_active_reservation_internal(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=internal_api_token,
    )


# One leg's answer: a response, or the exception the call raises.
_YES = "yes"
_NO = "no"
_UNANSWERED = {
    "connection refused": httpx.ConnectError("down"),
    "timeout": httpx.ReadTimeout("slow"),
    "500": _Resp(500, {"detail": "boom"}),
    "503": _Resp(503, {"detail": "groups"}),
    "403 naming yes": _Resp(403, {"allowed": True, "owns_active": True}),
    "404": _Resp(404, {"detail": "Not Found"}),
    "not json": _Resp(200, "<p>not json</p>"),
    "flag missing": _Resp(200, {}),
    "flag not a boolean": _Resp(200, {"allowed": "true", "owns_active": "true"}),
}
_ANSWERS = {
    _YES: _Resp(200, {"allowed": True, "owns_active": True}),
    _NO: _Resp(200, {"allowed": False, "owns_active": False}),
    **_UNANSWERED,
}


def _patch_legs(monkeypatch, acl: str, reservations: str) -> None:
    legs = {}
    for leg, name in (("acl", acl), ("res", reservations)):
        answer = _ANSWERS[name]
        legs[f"{leg}_{'exception' if isinstance(answer, Exception) else 'response'}"] = answer
    _patch_http(monkeypatch, **legs)


@pytest.mark.asyncio
@pytest.mark.parametrize("reservations", list(_ANSWERS))
@pytest.mark.parametrize("acl", list(_ANSWERS))
async def test_the_internal_check_is_yes_no_or_not_known(monkeypatch, acl, reservations):
    """A yes on either leg decides, whatever the other did; no needs a no from both;
    anything else raises, so an unanswered question is neither yes nor no."""
    _patch_legs(monkeypatch, acl, reservations)
    if _YES in (acl, reservations):
        assert await _internal_check() is True
    elif (acl, reservations) == (_NO, _NO):
        assert await _internal_check() is False
    else:
        with pytest.raises(AuthorityNotKnown):
            await _internal_check()


@pytest.mark.asyncio
async def test_the_internal_check_without_a_token_is_not_known_and_calls_nobody(monkeypatch):
    class _NeverCalled:
        def __init__(self, *a, **kw):
            raise AssertionError("must not attempt an HTTP call with no internal token")

    monkeypatch.setattr("herd_common.internal_client.httpx.AsyncClient", _NeverCalled)
    with pytest.raises(AuthorityNotKnown):
        await _internal_check(internal_api_token="")


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", list(_UNANSWERED))
async def test_a_person_s_request_reads_an_unanswered_question_as_no(monkeypatch, answer):
    """The request-time helpers keep their closed answer: False, never a raise."""
    _patch_legs(monkeypatch, answer, answer)
    assert (
        await user_has_manage_or_owns_active_reservation(
            user_id=USER_ID,
            device_id=DEVICE_ID,
            authorization=BEARER,
            acl_service_url=ACL_URL,
            reservations_service_url=RES_URL,
            internal_api_token=INTERNAL_TOKEN,
        )
        is False
    )
    assert await _FLAG_LEGS["check"][1]() is False


# --- A 200 whose JSON is not an object (issue #1096) -------------------------


class _RawJsonResp:
    """A 200 whose json() returns the given value verbatim (list, str, number)."""

    status_code = 200

    def __init__(self, body):
        self._body = body

    def json(self, **_kwargs):
        return self._body

    @property
    def text(self):
        return json.dumps(self._body)


_NON_OBJECT_BODIES = [[{"allowed": True, "owns_active": True}], "allowed", 1, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", _NON_OBJECT_BODIES)
async def test_acl_answer_not_an_object_is_no_grant(monkeypatch, body):
    """user_has_grant: a non-object 200 counts as no grant (never raises), so
    the reservation free pass still decides."""
    _patch_http(
        monkeypatch,
        acl_response=_RawJsonResp(body),
        res_response=_Resp(200, {"owns_active": False}),
    )
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=BEARER,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=INTERNAL_TOKEN,
    )
    assert result is False


@pytest.mark.asyncio
@pytest.mark.parametrize("body", _NON_OBJECT_BODIES)
async def test_reservations_answer_not_an_object_is_not_owner(monkeypatch, body):
    """_owns_active_reservation: a non-object 200 counts as not an owner."""
    _patch_http(
        monkeypatch,
        acl_response=_Resp(200, {"allowed": False}),
        res_response=_RawJsonResp(body),
    )
    result = await user_has_manage_or_owns_active_reservation(
        user_id=USER_ID,
        device_id=DEVICE_ID,
        authorization=BEARER,
        acl_service_url=ACL_URL,
        reservations_service_url=RES_URL,
        internal_api_token=INTERNAL_TOKEN,
    )
    assert result is False


# --- The flag reads go through the one reader and take a JSON boolean (issue #2032) ---

_FLAG_LEGS = {
    # leg: (the key read, the call, what it answers when the flag cannot be read: the
    # two request-time helpers say no, the leg of the internal check says not known)
    "check": (
        "allowed",
        lambda: user_has_grant(
            user_id=USER_ID,
            resource_type="device",
            resource_id=DEVICE_ID,
            permission="manage",
            authorization=BEARER,
            acl_service_url=ACL_URL,
        ),
        False,
    ),
    "internal_check": (
        "allowed",
        lambda: _explicit_acl_manage_internal(USER_ID, DEVICE_ID, ACL_URL, INTERNAL_TOKEN),
        None,
    ),
    "owns_active": (
        "owns_active",
        lambda: user_has_manage_or_owns_active_reservation(
            user_id=USER_ID,
            device_id=DEVICE_ID,
            authorization=None,
            acl_service_url=ACL_URL,
            reservations_service_url=RES_URL,
            internal_api_token=INTERNAL_TOKEN,
        ),
        False,
    ),
}
_NOT_A_FLAG = [None, "true", "false", "", 1, 0, 1.0, [True], {"value": True}]


def _answer(monkeypatch, content: bytes) -> None:
    resp = httpx.Response(200, content=content)
    _patch_http(monkeypatch, acl_response=resp, res_response=resp)


@pytest.mark.asyncio
@pytest.mark.parametrize("leg", list(_FLAG_LEGS))
@pytest.mark.parametrize("flag", [True, False])
async def test_a_json_boolean_is_the_answer(monkeypatch, leg, flag):
    key, call, _ = _FLAG_LEGS[leg]
    _answer(monkeypatch, json.dumps({key: flag}).encode())
    assert await call() is flag


@pytest.mark.asyncio
@pytest.mark.parametrize("leg", list(_FLAG_LEGS))
@pytest.mark.parametrize(
    "content,reason",
    [
        pytest.param(b"<p>not json</p>", "not_json", id="not_json"),
        pytest.param(b"[" * 100_000 + b"]" * 100_000, "too_deep", id="too_deep"),
        pytest.param(b"[true]", "wrong_type", id="list"),
        pytest.param(b"true", "wrong_type", id="bare_true"),
        pytest.param(b"null", "wrong_type", id="null"),
        pytest.param(b"{}", "wrong_field", id="missing"),
        *(pytest.param(flag, "wrong_field", id=f"flag_{flag!r}") for flag in _NOT_A_FLAG),
    ],
)
async def test_any_other_answer_is_never_a_yes_and_is_logged_by_its_reason(
    monkeypatch, caplog, leg, content, reason
):
    """The outcome of an unreachable peer on that leg, never an exception."""
    caplog.set_level("INFO")
    key, call, unread = _FLAG_LEGS[leg]
    if not isinstance(content, bytes):
        content = json.dumps({key: content}).encode()
    _answer(monkeypatch, content)
    assert await call() is unread
    [line] = [r for r in caplog.records if r.name == "herd_common.acl"]
    assert (line.getMessage(), line.flag, line.reason) == ("acl_answer_unusable", key, reason)
