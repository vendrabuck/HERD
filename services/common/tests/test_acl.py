"""Tests for the herd-common ACL helper.

Covers the explicit-grant path, the reservation-owner free pass (iter-3
widening), the closed-by-default behavior on every failure mode, and the check
made for a user who is not there (a scheduled job's creator): it is yes only
while auth says the account is active, no for an account that is not, and not
known when auth did not say.
"""

import itertools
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

AUTH_URL = "http://auth"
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
    account: httpx.Response | Exception | None = None,
) -> list[str]:
    """Install a fake httpx.AsyncClient that returns/raises per-peer, and return the
    list each request adds its peer to.

    acl.py issues its calls through herd_common.internal_client.call_service,
    which always calls client.request(method, url, ...): a GET on AUTH_URL for the
    state of the account (`account`; None answers as for an active one in no group),
    POST for the ACL check, GET for the reservations active-reservation check.
    """
    asked: list[str] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, method, url, **kwargs):
            if url.startswith(AUTH_URL):
                asked.append("auth")
                assert (method, url) == ("GET", f"{AUTH_URL}/internal/users/{USER_ID}/groups")
                assert kwargs["headers"] == {"X-Internal-Token": INTERNAL_TOKEN}
                assert kwargs["timeout"] == 5.0
                if isinstance(account, Exception):
                    raise account
                return httpx.Response(200, json=[]) if account is None else account
            asked.append("acl" if method == "POST" else "reservations")
            if method == "POST":
                if acl_exception is not None:
                    raise acl_exception
                return acl_response
            if res_exception is not None:
                raise res_exception
            return res_response

    monkeypatch.setattr("herd_common.internal_client.httpx.AsyncClient", FakeClient)
    return asked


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
        auth_service_url=AUTH_URL,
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


def _patch_legs(monkeypatch, acl: str, reservations: str, account=None) -> list[str]:
    legs = {}
    for leg, name in (("acl", acl), ("res", reservations)):
        answer = _ANSWERS[name]
        legs[f"{leg}_{'exception' if isinstance(answer, Exception) else 'response'}"] = answer
    return _patch_http(monkeypatch, account=account, **legs)


@pytest.mark.asyncio
@pytest.mark.parametrize("reservations", list(_ANSWERS))
@pytest.mark.parametrize("acl", list(_ANSWERS))
async def test_the_internal_check_is_yes_no_or_not_known(monkeypatch, acl, reservations):
    """For an active account: a yes on either leg decides, whatever the other did; no
    needs a no from both; anything else raises, so an unanswered question is neither yes
    nor no."""
    _patch_legs(monkeypatch, acl, reservations)
    if _YES in (acl, reservations):
        assert await _internal_check() is True
    elif (acl, reservations) == (_NO, _NO):
        assert await _internal_check() is False
    else:
        with pytest.raises(AuthorityNotKnown):
            await _internal_check()


_GROUP = {"id": str(uuid.uuid4()), "name": "lab"}
# What auth answers about the account, and what that says: active, not active, or
# nothing. Auth answers the same 404 for an account that is inactive and for an id it
# does not know.
_ACCOUNT = {
    "active, in no group": (True, httpx.Response(200, json=[])),
    "active, in a group": (True, httpx.Response(200, json=[_GROUP])),
    "inactive or unknown": (False, httpx.Response(404, json={"detail": "User not found"})),
    "connection refused": (None, httpx.ConnectError("down")),
    "timeout": (None, httpx.ReadTimeout("slow")),
    "401": (None, httpx.Response(401, json={"detail": "Could not validate credentials"})),
    "403": (None, httpx.Response(403, json={"detail": "Invalid internal token"})),
    "500": (None, httpx.Response(500, json=[_GROUP])),
    "503": (None, httpx.Response(503, json={"detail": "Internal API token not configured"})),
    "204": (None, httpx.Response(204)),
    "a redirect": (None, httpx.Response(307, json=[_GROUP], headers={"Location": "/x"})),
    "not json": (None, httpx.Response(200, content=b"<p>not json</p>")),
    "nested too deep": (None, httpx.Response(200, content=b"[" * 100_000 + b"]" * 100_000)),
    "not a list": (None, httpx.Response(200, json={"is_active": True})),
    "null": (None, httpx.Response(200, json=None)),
    "a list of no groups": (None, httpx.Response(200, json=[_GROUP, "lab"])),
    "a group without an id": (None, httpx.Response(200, json=[{"name": "lab"}])),
}


def _expected(active: bool | None, acl: str, reservations: str) -> tuple:
    """The answer and the peers asked: an account that is not active is a no, and one
    auth said nothing about is not known, before anyone else is asked."""
    if not active:
        return ("not known" if active is None else False), ["auth"]
    if acl == _YES:
        return True, ["auth", "acl"]
    everyone = ["auth", "acl", "reservations"]
    if reservations == _YES:
        return True, everyone
    return (False if acl == reservations == _NO else "not known"), everyone


@pytest.mark.asyncio
@pytest.mark.parametrize("account", list(_ACCOUNT))
async def test_the_internal_check_is_yes_only_for_an_active_account(monkeypatch, account):
    """Every answer about the account, crossed with every answer of acl and of
    reservations."""
    active, answer = _ACCOUNT[account]
    for acl, reservations in itertools.product(_ANSWERS, repeat=2):
        asked = _patch_legs(monkeypatch, acl, reservations, account=answer)
        try:
            said = await _internal_check()
        except AuthorityNotKnown:
            said = "not known"
        assert (said, asked) == _expected(active, acl, reservations), (acl, reservations)


@pytest.mark.asyncio
async def test_an_unusable_answer_about_the_account_is_logged_by_its_reason(monkeypatch, caplog):
    """One line each: the exception's class, the status, or the reader's fixed reason, and
    nothing else of what was raised or sent."""
    caplog.set_level("INFO")
    for name, message, field, value in (
        ("connection refused", "account_state_unreachable", "error", "ConnectError"),
        ("timeout", "account_state_unreachable", "error", "ReadTimeout"),
        ("403", "account_state_unusable", "reason", "status 403"),
        ("a redirect", "account_state_unusable", "reason", "status 307"),
        ("not json", "account_state_unusable", "reason", "not_json"),
        ("a list of no groups", "account_state_unusable", "reason", "wrong_field"),
    ):
        caplog.clear()
        _patch_legs(monkeypatch, _YES, _YES, account=_ACCOUNT[name][1])
        with pytest.raises(AuthorityNotKnown):
            await _internal_check()
        [line] = [r for r in caplog.records if r.name == "herd_common.acl"]
        assert (line.getMessage(), getattr(line, field)) == (message, value), name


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
