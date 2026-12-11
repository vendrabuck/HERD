"""Auth talks only to the directory server it was configured with (IAM-LDAP-17).

Every LDAP connection auth opens is built by `ldap_service._build_server` and
`ldap_service._build_connection`, which turn off ldap3's referral following from
both sides (`allowed_referral_hosts=[]`, `auto_referrals=False`). An answer that
names another server, a referral result to a search, a bind, or a StartTLS, is
read as the directory being unavailable for that operation through each
caller's existing failure path (the user bind excepted: there it is a refusal,
IAM-LDAP-5). Search result references are not followed either, and a listing
that carries them holds the configured server's entries alone.

These run the real ldap3 client over tests/_wire_directory.py, which replaces
only the socket: ldap3's own referral handling runs, so a second connection the
library opened on its own would show in `wire.opened`. The first test proves
the wire does show one, with ldap3's defaults.
"""

from __future__ import annotations

import logging

import anyio
import pytest
from app.config import settings
from app.models.user import User
from app.services import ldap_service
from ldap3 import NONE, SIMPLE, SUBTREE, Connection, Server
from ldap3.core.results import RESULT_INVALID_CREDENTIALS, RESULT_REFERRAL, RESULT_SUCCESS
from sqlalchemy import func, select

from tests import _wire_directory as wire_lib
from tests._harness import TestSessionLocal
from tests._wire_directory import (
    CONFIGURED_HOST,
    OTHER_HOST,
    OTHER_URI,
    bind_response,
    extended_response,
    search_done,
    search_entry,
    search_reference,
)

SERVICE_DN = "cn=svc,dc=example,dc=com"
SERVICE_PASSWORD = "svc-pw"
USER_BASE = "ou=people,dc=example,dc=com"
GROUP_DN = "cn=herd-eng,ou=groups,dc=example,dc=com"
ALICE_DN = f"uid=alice,{USER_BASE}"
USER_PASSWORD = "alice-pw"
REFERRAL = (OTHER_URI,)
REFERRAL_TEXT = ldap_service._REFERRAL_TEXT


@pytest.fixture(autouse=True)
def ldap_mode(monkeypatch):
    for name, value in {
        "auth_method": "ldap",
        "ldap_server_url": f"ldap://{CONFIGURED_HOST}",
        "ldap_bind_dn": SERVICE_DN,
        "ldap_bind_password": SERVICE_PASSWORD,
        "ldap_user_base_dn": USER_BASE,
        "ldap_user_filter": "(uid={username})",
        "ldap_email_attribute": "mail",
        "ldap_username_attribute": "uid",
        "ldap_group_name_attribute": "cn",
        "ldap_group_member_attribute": "member",
        "ldap_use_tls": False,
        "ldap_disabled_filter": "(nsAccountLock=TRUE)",
    }.items():
        monkeypatch.setattr(settings, name, value, raising=False)


@pytest.fixture
def wire(monkeypatch):
    """The wire, with the configured host answering a login for alice and the
    other host scripted too, so a connection to it would get answers and the
    test sees everything sent there."""
    directory = wire_lib.install(monkeypatch)
    configured = directory.script(CONFIGURED_HOST)
    configured.search = lambda base, scope: [
        search_entry(ALICE_DN, {"mail": ["alice@example.com"], "uid": ["alice"]}),
        search_done(),
    ]
    other = directory.script(OTHER_HOST)
    other.search = lambda base, scope: [
        search_entry(f"uid=alice,{USER_BASE}", {"mail": ["other@example.com"], "uid": ["alice"]}),
        search_done(),
    ]
    return directory


def _answer_searches_with_a_referral(directory) -> None:
    directory.script(CONFIGURED_HOST).search = lambda base, scope: [
        search_done(RESULT_REFERRAL, REFERRAL)
    ]


def _assert_only_the_configured_server(directory) -> None:
    assert directory.opened_hosts, "the operation opened no connection at all"
    assert set(directory.opened_hosts) == {CONFIGURED_HOST}
    assert {bind.host for bind in directory.binds} <= {CONFIGURED_HOST}


def _referral_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "action", None) == "ldap_referral_not_followed"]


def _assert_no_referral_text_logged(caplog) -> None:
    for record in caplog.records:
        text = record.getMessage() + repr(record.__dict__)
        assert OTHER_HOST not in text
        assert OTHER_URI not in text


# ---------------------------------------------------------------------------
# The wire runs ldap3's own referral handling.
# ---------------------------------------------------------------------------


def test_ldap3_defaults_repeat_a_referred_search_on_the_named_server(wire):
    """With ldap3's defaults (no allowed_referral_hosts, auto_referrals on), a
    search answered with a referral is repeated on the server it names, on a
    connection of the library's own, and that server's entries come back as the
    answer. This is what the builders turn off; it also proves the wire shows a
    connection the library opens on its own."""
    _answer_searches_with_a_referral(wire)
    conn = Connection(
        Server(f"ldap://{CONFIGURED_HOST}", get_info=NONE),
        user=SERVICE_DN,
        password=SERVICE_PASSWORD,
        authentication=SIMPLE,
    )
    assert conn.bind()
    conn.search(USER_BASE, "(uid=alice)", SUBTREE, attributes=["mail"])
    assert wire.opened_hosts == [CONFIGURED_HOST, OTHER_HOST]
    assert conn.result["result"] == RESULT_SUCCESS
    assert [e.mail.value for e in conn.entries] == ["other@example.com"]
    conn.unbind()


# ---------------------------------------------------------------------------
# The builders: every connection kind carries both options.
# ---------------------------------------------------------------------------


async def _open_service(_directory):
    conn = ldap_service._open_service_connection()
    ldap_service._close_connection(conn)


async def _open_run_connection(_directory):
    holder = ldap_service.RunConnection()
    holder.get()
    holder.close()


async def _user_bind(_directory):
    assert ldap_service._bind_as_user(ALICE_DN, USER_PASSWORD) is True


_CONNECTION_KINDS = {
    "service_connection": _open_service,
    "run_connection": _open_run_connection,
    "user_bind": _user_bind,
}


@pytest.mark.parametrize("open_kind", _CONNECTION_KINDS.values(), ids=_CONNECTION_KINDS.keys())
async def test_every_connection_kind_follows_no_referral(wire, open_kind):
    await open_kind(wire)
    assert len(wire.connections) == 1
    (conn,) = wire.connections
    assert conn.server.host == CONFIGURED_HOST
    assert conn.server.allowed_referral_hosts == []
    assert conn.auto_referrals is False
    # The bind ran with the pyasn1 decoder; what runs after it uses ldap3's own.
    assert conn.fast_decoder is True
    assert conn.read_only is True
    assert conn.receive_timeout == ldap_service._RECEIVE_TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# A referral result at each caller: unavailable, nothing opened elsewhere.
# ---------------------------------------------------------------------------


async def _login(_holder):
    return await ldap_service.bind_user("alice", USER_PASSWORD)


async def _fetch_group(holder):
    return await ldap_service.fetch_group(GROUP_DN, run_holder=holder)


async def _resolve_member(_holder):
    return await ldap_service.resolve_member(ALICE_DN)


async def _resolve_members(holder):
    return await ldap_service.resolve_members([ALICE_DN], run_holder=holder)


async def _presence_probe(holder):
    return await ldap_service.user_present_by_email("alice@example.com", run_holder=holder)


async def _present_emails(holder):
    return await ldap_service.present_emails(run_holder=holder)


async def _disabled_emails(holder):
    return await ldap_service.disabled_emails(run_holder=holder)


_SEARCH_CALLERS = {
    "login_search": (_login, "search"),
    "fetch_group": (_fetch_group, "search"),
    "resolve_member": (_resolve_member, "search"),
    "resolve_members": (_resolve_members, "search"),
    "presence_probe": (_presence_probe, "search"),
    "present_emails": (_present_emails, "paged_search"),
    "disabled_emails": (_disabled_emails, "paged_search"),
}


@pytest.mark.parametrize("shared", [False, True], ids=["own_connection", "run_connection"])
@pytest.mark.parametrize(
    ("call", "operation"), _SEARCH_CALLERS.values(), ids=_SEARCH_CALLERS.keys()
)
async def test_a_search_answered_with_a_referral_is_unavailable_at_every_caller(
    wire, caplog, call, operation, shared
):
    _answer_searches_with_a_referral(wire)
    with caplog.at_level(logging.INFO):
        async with ldap_service.run_connection() as holder:
            with pytest.raises(ldap_service.LdapUnavailableError) as raised:
                await call(holder if shared else None)
    assert str(raised.value) == f"{operation}: {REFERRAL_TEXT}"
    # A directory answer, not a transport failure: a run's shared connection
    # is not retried on a fresh one.
    assert raised.value.__cause__ is None
    assert wire.opened_hosts == [CONFIGURED_HOST]
    _assert_only_the_configured_server(wire)
    records = _referral_records(caplog)
    assert [(r.levelname, r.getMessage(), r.operation) for r in records] == [
        (
            "WARNING",
            "LDAP answer was a referral to another server, which auth does not follow",
            operation,
        )
    ]
    _assert_no_referral_text_logged(caplog)


async def test_a_base_search_with_an_entry_and_a_referral_result_is_unavailable(wire):
    """A referral result is no answer even when entries came with it."""
    wire.script(CONFIGURED_HOST).search = lambda base, scope: [
        search_entry(GROUP_DN, {"cn": ["herd-eng"], "member": [ALICE_DN]}),
        search_done(RESULT_REFERRAL, REFERRAL),
    ]
    with pytest.raises(ldap_service.LdapUnavailableError, match=REFERRAL_TEXT):
        await ldap_service.fetch_group(GROUP_DN)
    _assert_only_the_configured_server(wire)


async def test_a_service_bind_answered_with_a_referral_is_unavailable(wire, caplog):
    wire.script(CONFIGURED_HOST).bind = lambda dn, pw: bind_response(RESULT_REFERRAL, REFERRAL)
    with caplog.at_level(logging.INFO):
        with pytest.raises(ldap_service.LdapUnavailableError) as login:
            await ldap_service.bind_user("alice", USER_PASSWORD)
        with pytest.raises(ldap_service.LdapUnavailableError) as sync:
            await ldap_service.fetch_group(GROUP_DN)
    assert str(login.value) == str(sync.value) == f"service_bind: {REFERRAL_TEXT}"
    assert wire.opened_hosts == [CONFIGURED_HOST, CONFIGURED_HOST]
    _assert_only_the_configured_server(wire)
    assert [r.operation for r in _referral_records(caplog)] == ["service_bind", "service_bind"]
    _assert_no_referral_text_logged(caplog)


async def test_a_user_bind_answered_with_a_referral_is_refused_on_the_configured_server(
    wire, caplog
):
    """IAM-LDAP-5: every answer to the user bind is the refusal, a referral
    included, so an existing account is not told apart from an unknown one.
    The bind reaches the configured server once and no other."""

    def bind(dn, password):
        if dn == ALICE_DN:
            return bind_response(RESULT_REFERRAL, REFERRAL)
        return bind_response()

    wire.script(CONFIGURED_HOST).bind = bind
    with caplog.at_level(logging.INFO):
        assert await ldap_service.bind_user("alice", USER_PASSWORD) is None
    _assert_only_the_configured_server(wire)
    assert [(b.host, b.dn, b.password) for b in wire.binds] == [
        (CONFIGURED_HOST, SERVICE_DN, SERVICE_PASSWORD.encode()),
        (CONFIGURED_HOST, ALICE_DN, USER_PASSWORD.encode()),
    ]
    assert [r.operation for r in _referral_records(caplog)] == ["user_bind"]
    _assert_no_referral_text_logged(caplog)


async def test_a_user_bind_refused_without_a_referral_logs_no_referral(wire, caplog):
    """The referral WARNING is the referral's alone: a wrong password is not one."""

    def bind(dn, password):
        if dn == ALICE_DN:
            return bind_response(RESULT_INVALID_CREDENTIALS)
        return bind_response()

    wire.script(CONFIGURED_HOST).bind = bind
    with caplog.at_level(logging.INFO):
        assert await ldap_service.bind_user("alice", USER_PASSWORD) is None
    assert _referral_records(caplog) == []


@pytest.mark.parametrize("phase", ["service", "user"])
async def test_a_start_tls_answered_with_a_referral_is_unavailable(
    wire, monkeypatch, caplog, phase
):
    monkeypatch.setattr(settings, "ldap_use_tls", True, raising=False)
    wire.script(CONFIGURED_HOST).start_tls = lambda: extended_response(RESULT_REFERRAL, REFERRAL)
    with caplog.at_level(logging.INFO):
        with pytest.raises(ldap_service.LdapUnavailableError) as raised:
            if phase == "service":
                await ldap_service.bind_user("alice", USER_PASSWORD)
            else:
                await anyio.to_thread.run_sync(ldap_service._bind_as_user, ALICE_DN, USER_PASSWORD)
    assert str(raised.value) == f"start_tls: {REFERRAL_TEXT}"
    assert wire.opened_hosts == [CONFIGURED_HOST]
    assert wire.binds == []
    assert [r.operation for r in _referral_records(caplog)] == ["start_tls"]
    _assert_no_referral_text_logged(caplog)


# ---------------------------------------------------------------------------
# Each option alone keeps the connection on the configured server.
# ---------------------------------------------------------------------------


def _undo_in_builder(monkeypatch, undo) -> None:
    """Wrap the real _build_connection and undo one of its two options on what
    it built, so the test sees what the other option does alone."""
    build = ldap_service._build_connection

    def build_then_undo(**kwargs):
        conn = build(**kwargs)
        undo(conn)
        return conn

    monkeypatch.setattr(ldap_service, "_build_connection", build_then_undo)


def _library_auto_referrals(conn) -> None:
    conn.auto_referrals = True


def _library_referral_hosts(conn) -> None:
    conn.server.allowed_referral_hosts = [("*", True)]


async def _login_search_referral(directory):
    _answer_searches_with_a_referral(directory)
    with pytest.raises(ldap_service.LdapUnavailableError):
        await ldap_service.bind_user("alice", USER_PASSWORD)


async def _run_connection_search_referral(directory):
    _answer_searches_with_a_referral(directory)
    async with ldap_service.run_connection() as holder:
        with pytest.raises(ldap_service.LdapUnavailableError):
            await ldap_service.present_emails(run_holder=holder)


async def _user_bind_referral(directory):
    def bind(dn, password):
        if dn == ALICE_DN:
            return bind_response(RESULT_REFERRAL, REFERRAL)
        return bind_response()

    directory.script(CONFIGURED_HOST).bind = bind
    assert await ldap_service.bind_user("alice", USER_PASSWORD) is None


async def _service_bind_referral(directory):
    directory.script(CONFIGURED_HOST).bind = lambda dn, pw: bind_response(RESULT_REFERRAL, REFERRAL)
    with pytest.raises(ldap_service.LdapUnavailableError):
        await ldap_service.fetch_group(GROUP_DN)


_REFERRAL_ANSWERS = {
    "login_search": _login_search_referral,
    "run_connection_search": _run_connection_search_referral,
    "user_bind": _user_bind_referral,
    "service_bind": _service_bind_referral,
}
_ONE_OPTION_UNDONE = {
    "server_option_alone": _library_auto_referrals,
    "connection_option_alone": _library_referral_hosts,
}


@pytest.mark.parametrize("undo", _ONE_OPTION_UNDONE.values(), ids=_ONE_OPTION_UNDONE.keys())
@pytest.mark.parametrize("answer", _REFERRAL_ANSWERS.values(), ids=_REFERRAL_ANSWERS.keys())
async def test_each_option_alone_opens_nothing_elsewhere(wire, monkeypatch, undo, answer):
    _undo_in_builder(monkeypatch, undo)
    await answer(wire)
    _assert_only_the_configured_server(wire)


# ---------------------------------------------------------------------------
# Search result references: the configured server's entries, nothing followed.
# ---------------------------------------------------------------------------


async def test_a_login_search_with_a_reference_signs_in_the_configured_servers_entry(wire):
    wire.script(CONFIGURED_HOST).search = lambda base, scope: [
        search_entry(ALICE_DN, {"mail": ["alice@example.com"], "uid": ["alice"]}),
        search_reference(OTHER_URI),
        search_done(),
    ]
    identity = await ldap_service.bind_user("alice", USER_PASSWORD)
    assert identity == ldap_service.LdapIdentity(
        username="alice", email="alice@example.com", dn=ALICE_DN
    )
    _assert_only_the_configured_server(wire)


async def test_an_enumeration_with_references_lists_the_configured_servers_entries(wire):
    wire.script(CONFIGURED_HOST).search = lambda base, scope: [
        search_entry(ALICE_DN, {"mail": ["Alice@Example.com"], "uid": ["alice"]}),
        search_reference(OTHER_URI),
        search_entry(f"uid=bob,{USER_BASE}", {"mail": ["bob@example.com"], "uid": ["bob"]}),
        search_reference(f"ldap://{OTHER_HOST}/ou=more,dc=example,dc=com"),
        search_done(),
    ]
    present = await ldap_service.present_emails()
    assert set(present) == {"alice@example.com", "bob@example.com"}
    _assert_only_the_configured_server(wire)


async def test_a_name_whose_only_match_is_behind_a_reference_is_not_found(wire):
    wire.script(CONFIGURED_HOST).search = lambda base, scope: [
        search_reference(OTHER_URI),
        search_done(),
    ]
    assert await ldap_service.bind_user("alice", USER_PASSWORD) is None
    _assert_only_the_configured_server(wire)
    assert [b.dn for b in wire.binds] == [SERVICE_DN]


# ---------------------------------------------------------------------------
# Functional: the login route and the mapping route.
# ---------------------------------------------------------------------------

UNAVAILABLE = {"detail": "Directory unavailable, credentials not checked"}
INVALID = {"detail": "Invalid credentials"}


@pytest.fixture
async def client(make_client):
    async with make_client() as ac:
        yield ac


async def _user_count() -> int:
    async with TestSessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(User))).scalar_one()


_LOGIN_REFERRALS = {
    "search": (_answer_searches_with_a_referral, 503, UNAVAILABLE),
    "service_bind": (
        lambda d: setattr(
            d.script(CONFIGURED_HOST),
            "bind",
            lambda dn, pw: bind_response(RESULT_REFERRAL, REFERRAL),
        ),
        503,
        UNAVAILABLE,
    ),
    "user_bind": (
        lambda d: setattr(
            d.script(CONFIGURED_HOST),
            "bind",
            lambda dn, pw: (
                bind_response(RESULT_REFERRAL, REFERRAL) if dn == ALICE_DN else bind_response()
            ),
        ),
        401,
        INVALID,
    ),
}


@pytest.mark.parametrize(
    ("script", "status", "body"), _LOGIN_REFERRALS.values(), ids=_LOGIN_REFERRALS.keys()
)
async def test_the_login_route_answers_a_referral_without_a_session_or_an_account(
    client, wire, caplog, script, status, body
):
    script(wire)
    with caplog.at_level(logging.INFO):
        response = await client.post("/login", json={"email": "alice", "password": USER_PASSWORD})
    assert (response.status_code, response.json()) == (status, body)
    assert "access_token" not in response.text
    assert OTHER_HOST not in response.text
    assert await _user_count() == 0
    _assert_only_the_configured_server(wire)
    _assert_no_referral_text_logged(caplog)
    for record in caplog.records:
        assert USER_PASSWORD not in record.getMessage()


async def test_the_login_route_still_signs_in_through_the_wire(client, wire):
    """The same route and wire with no referral: the answers above are the
    referral's, not the harness's."""
    response = await client.post("/login", json={"email": "alice", "password": USER_PASSWORD})
    assert response.status_code == 200, response.text
    assert await _user_count() == 1
