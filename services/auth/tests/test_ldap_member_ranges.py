"""A group's member list is read whole or the group is unread (IAM-LDAP-18, issue #2030).

Active Directory answers a multi-valued attribute that holds more values than its
MaxValRange (1,500 by default) in ranges: the values of the group's own search
arrive under `member;range=0-1499` (an empty plain `member` beside it, if a server
sends one, carries no value and is ignored), and each base search for
`member;range=<next>-*` returns the next range until one ends in `*`. Auth turns
ldap3's own walk off (`auto_range=False`, with `return_empty_attributes=False`) and
walks the ranges itself in `ldap_service._member_values`, at most
`_MEMBER_RANGE_MAX_SEARCHES` searches a read, taking the list only from a walk that
reached the final range. Every other attribute auth reads refuses an answer in ranges.

These run the real ldap3 client over tests/_wire_directory.py: real BER in, the
library's own decoding, no socket. `RangedGroup` plays the directory's ranges and
answers at most `hard_stop` searches; the next one raises `RunawayRangeError`, an
AssertionError ldap_service never classifies, so a read with no bound fails the test
instead of spinning.
"""

from __future__ import annotations

import logging

import pytest
from app.config import settings
from app.services import ldap_service
from ldap3.core.results import RESULT_BUSY, RESULT_SUCCESS

from tests import _wire_directory as wire_lib
from tests._wire_directory import (
    BACKWARDS,
    BUSY,
    BUSY_NO_ENTRY,
    CONFIGURED_HOST,
    EMPTY_PLAIN_AND_RANGE,
    FAULTS,
    GAP,
    MALFORMED,
    NO_ENTRY,
    NO_RANGE,
    OVERLAP,
    PLAIN_AND_RANGE,
    PLAIN_VALUE_AND_RANGE,
    REFERRAL,
    TWO_RANGES,
    RangedGroup,
    RunawayRangeError,
    search_done,
    search_entry,
)

SERVICE_DN = "cn=svc,dc=example,dc=com"
SERVICE_PASSWORD = "svc-pw"
PEOPLE = "ou=people,dc=example,dc=com"
GROUP_DN = "cn=herd-eng,ou=groups,dc=example,dc=com"
ALICE_DN = f"uid=alice,{PEOPLE}"
USER_PASSWORD = "alice-pw"
BOUND = 1000
UNREAD_ACTION = "ldap_group_member_range_unread"
BOUND_ACTION = "ldap_group_member_range_bound"


@pytest.fixture(autouse=True)
def ldap_mode(monkeypatch):
    for name, value in {
        "auth_method": "ldap",
        "ldap_server_url": f"ldap://{CONFIGURED_HOST}",
        "ldap_bind_dn": SERVICE_DN,
        "ldap_bind_password": SERVICE_PASSWORD,
        "ldap_user_base_dn": PEOPLE,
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
    directory = wire_lib.install(monkeypatch)
    directory.script(CONFIGURED_HOST)
    return directory


def _members(count: int) -> list[str]:
    return [f"uid=user{n},{PEOPLE}" for n in range(count)]


def _serve(directory, group: RangedGroup) -> RangedGroup:
    directory.script(CONFIGURED_HOST).search_attributes = group.answer
    return group


def _fetch(shared: bool):
    """The group read on a private connection, or on a run's shared connection
    that is already open, so a transport failure there would be retried."""
    if not shared:
        return ldap_service._fetch_group_sync(GROUP_DN)
    holder = ldap_service.RunConnection()
    try:
        holder.get()
        return ldap_service._fetch_group_sync(GROUP_DN, holder)
    finally:
        holder.close()


def _records(caplog, action: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "action", None) == action]


def _assert_no_directory_text(records: list[logging.LogRecord]) -> None:
    for record in records:
        text = record.getMessage() + repr(record.__dict__)
        for directory_text in ("dc=example", "herd-eng", "uid=", "endless", "elsewhere"):
            assert directory_text not in text, text


# ---------------------------------------------------------------------------
# Whole reads.
# ---------------------------------------------------------------------------


def test_the_bound_is_one_thousand_searches():
    assert ldap_service._MEMBER_RANGE_MAX_SEARCHES == BOUND


def test_a_member_attribute_answered_whole_is_read_in_one_search(wire):
    group = _serve(wire, RangedGroup(GROUP_DN, _members(3), size=5, plain_when_whole=True))
    entry = ldap_service._fetch_group_sync(GROUP_DN)
    assert entry.member_dns == tuple(_members(3))
    assert entry.name == "herd-eng"
    assert group.asked == ["member"]


def test_a_group_in_one_range_is_read_whole(wire):
    group = _serve(wire, RangedGroup(GROUP_DN, _members(3), size=5))
    entry = ldap_service._fetch_group_sync(GROUP_DN)
    assert entry.member_dns == tuple(_members(3))
    assert group.asked == ["member"]


@pytest.mark.parametrize(
    ("count", "size", "asked"),
    [
        (4, 2, ["member", "member;range=2-*"]),
        (7, 2, ["member", "member;range=2-*", "member;range=4-*", "member;range=6-*"]),
        (6, 2, ["member", "member;range=2-*", "member;range=4-*"]),
        (3001, 1500, ["member", "member;range=1500-*", "member;range=3000-*"]),
    ],
    ids=["two_ranges", "four_ranges_last_short", "three_ranges_last_full", "active_directory"],
)
@pytest.mark.parametrize("shared", [False, True], ids=["own_connection", "run_connection"])
def test_a_group_in_several_ranges_is_read_whole(wire, count, size, asked, shared):
    """The member attribute arrives only under ranged names: without the walk
    it would read as an empty group, and every member would be removed."""
    group = _serve(wire, RangedGroup(GROUP_DN, _members(count), size=size))
    entry = _fetch(shared)
    assert entry.member_dns == tuple(_members(count))
    assert entry.name == "herd-eng"
    assert entry.unreadable_members == 0
    assert group.asked == asked
    # Every range on the one connection the read opened.
    assert wire.opened_hosts == [CONFIGURED_HOST]


def _scripted(directory, answers: list[list[bytes]]) -> list[list[str]]:
    """Answer the n-th search with answers[n - 1]; returns what each asked for."""
    asked: list[list[str]] = []

    def answer(base, scope, attributes):
        asked.append(attributes)
        return answers[len(asked) - 1]

    directory.script(CONFIGURED_HOST).search_attributes = answer
    return asked


def test_a_final_range_with_no_values_ends_the_list(wire):
    asked = _scripted(
        wire,
        [
            [
                search_entry(GROUP_DN, {"cn": ["herd-eng"], "member;range=0-1": ["a=1", "a=2"]}),
                search_done(),
            ],
            [search_entry(GROUP_DN, {"member;range=2-*": []}), search_done()],
        ],
    )
    entry = ldap_service._fetch_group_sync(GROUP_DN)
    assert entry.member_dns == ("a=1", "a=2")
    assert asked == [["cn", "member"], ["member;range=2-*"]]


def test_a_range_named_in_another_case_is_read_whole(wire):
    _scripted(
        wire,
        [
            [
                search_entry(GROUP_DN, {"cn": ["herd-eng"], "Member;Range=0-1": ["a=1", "a=2"]}),
                search_done(),
            ],
            [search_entry(GROUP_DN, {"MEMBER;RANGE=2-*": ["a=3"]}), search_done()],
        ],
    )
    entry = ldap_service._fetch_group_sync(GROUP_DN)
    assert entry.member_dns == ("a=1", "a=2", "a=3")


def test_a_member_value_that_is_not_text_in_a_range_is_counted(wire):
    """The ranges' values go through the same text rule as a whole attribute's
    (IAM-LDAP-15): one that is not text is left out and counted."""
    _scripted(
        wire,
        [
            [
                search_entry(GROUP_DN, {"cn": ["herd-eng"], "member;range=0-1": ["a=1", b"\xff"]}),
                search_done(),
            ],
            [search_entry(GROUP_DN, {"member;range=2-*": ["a=3"]}), search_done()],
        ],
    )
    entry = ldap_service._fetch_group_sync(GROUP_DN)
    assert entry.member_dns == ("a=1", "a=3")
    assert entry.unreadable_members == 1


# ---------------------------------------------------------------------------
# Any failure of any range: unavailable, with fixed text, nothing gathered used.
# ---------------------------------------------------------------------------

_STOPPED = "group member read stopped: "
_AMBIGUOUS = (
    "an answer holds the member attribute in more than one range, or both with values and in ranges"
)
_TEXTS = {
    BUSY: _STOPPED + f"a range search ended with result code {RESULT_BUSY}",
    BUSY_NO_ENTRY: _STOPPED + f"a range search ended with result code {RESULT_BUSY}",
    NO_ENTRY: _STOPPED + "a range search returned no entry",
    NO_RANGE: _STOPPED + "an answer holds no range of the member attribute",
    GAP: _STOPPED + "an answer's range does not start where the last one ended",
    OVERLAP: _STOPPED + "an answer's range does not start where the last one ended",
    MALFORMED: _STOPPED + "an answer's range is not of the form <first>-<last> or <first>-*",
    BACKWARDS: _STOPPED + "an answer's range is not of the form <first>-<last> or <first>-*",
    TWO_RANGES: _STOPPED + _AMBIGUOUS,
    PLAIN_AND_RANGE: _STOPPED + _AMBIGUOUS,
    PLAIN_VALUE_AND_RANGE: _STOPPED + _AMBIGUOUS,
}
_REASONS = {
    BUSY: ldap_service.MEMBER_RANGE_RESULT,
    BUSY_NO_ENTRY: ldap_service.MEMBER_RANGE_RESULT,
    NO_ENTRY: ldap_service.MEMBER_RANGE_NO_ENTRY,
    NO_RANGE: ldap_service.MEMBER_RANGE_NO_RANGE,
    GAP: ldap_service.MEMBER_RANGE_WRONG_START,
    OVERLAP: ldap_service.MEMBER_RANGE_WRONG_START,
    MALFORMED: ldap_service.MEMBER_RANGE_MALFORMED,
    BACKWARDS: ldap_service.MEMBER_RANGE_MALFORMED,
    TWO_RANGES: ldap_service.MEMBER_RANGE_AMBIGUOUS,
    PLAIN_AND_RANGE: ldap_service.MEMBER_RANGE_AMBIGUOUS,
    PLAIN_VALUE_AND_RANGE: ldap_service.MEMBER_RANGE_AMBIGUOUS,
}
# Seven members in ranges of two: 0-1, 2-3, 4-5, 6-*. The first range comes with
# the group's own search; a fault there that would answer the group whole or not
# at all (no entry, no range, an answer with no done) is that search's own
# outcome, IAM-SYNC-2, so only the faults that leave a ranged answer apply.
_POSITIONS = {"first": 1, "middle": 3, "last": 4}
_FIRST_RANGE_FAULTS = (BUSY, GAP, MALFORMED, TWO_RANGES, PLAIN_AND_RANGE, PLAIN_VALUE_AND_RANGE)
_CASES = [
    pytest.param(fault, number, id=f"{fault}-{position}")
    for position, number in _POSITIONS.items()
    for fault in _TEXTS
    if number != 1 or fault in _FIRST_RANGE_FAULTS
    if not (fault == BACKWARDS and number == 1)
]


@pytest.mark.parametrize("shared", [False, True], ids=["own_connection", "run_connection"])
@pytest.mark.parametrize(("fault", "number"), _CASES)
def test_a_range_that_fails_makes_the_group_unread(wire, caplog, fault, number, shared):
    group = _serve(wire, RangedGroup(GROUP_DN, _members(7), size=2, faults={number: fault}))
    with caplog.at_level(logging.INFO, logger="app.services.ldap_service"):
        with pytest.raises(ldap_service.LdapUnavailableError) as raised:
            _fetch(shared)
    assert str(raised.value) == _TEXTS[fault]
    # A fresh error, never a transport failure: a run's shared connection does
    # not retry it, and the walk stops at the failing search.
    assert raised.value.__cause__ is None
    assert group.searches == number
    assert wire.opened_hosts == [CONFIGURED_HOST]
    unread = _records(caplog, UNREAD_ACTION)
    assert [(r.levelname, r.getMessage(), r.reason, r.searches) for r in unread] == [
        (
            "WARNING",
            "LDAP group member list was not read whole; the group is skipped as unread",
            _REASONS[fault],
            number,
        )
    ]
    _assert_no_directory_text(unread)


def test_every_fault_the_double_scripts_is_in_the_matrix():
    """A fault kind added to RangedGroup without a row above fails here; the
    referral has its own test below."""
    assert set(_TEXTS) | {REFERRAL} == set(FAULTS)


@pytest.mark.parametrize("shared", [False, True], ids=["own_connection", "run_connection"])
@pytest.mark.parametrize("number", _POSITIONS.values(), ids=_POSITIONS.keys())
def test_an_empty_plain_member_beside_a_range_is_ignored_and_the_group_read_whole(
    wire, caplog, number, shared
):
    """A plain member with no value beside the range adds nothing to the list:
    the read takes the range and goes on. One with a value is refused
    (PLAIN_VALUE_AND_RANGE in the matrix above)."""
    group = _serve(
        wire,
        RangedGroup(GROUP_DN, _members(7), size=2, faults={number: EMPTY_PLAIN_AND_RANGE}),
    )
    with caplog.at_level(logging.INFO, logger="app.services.ldap_service"):
        entry = _fetch(shared)
    assert entry.member_dns == tuple(_members(7))
    assert entry.unreadable_members == 0
    assert group.searches == 4
    assert group.asked == ["member", "member;range=2-*", "member;range=4-*", "member;range=6-*"]
    assert wire.opened_hosts == [CONFIGURED_HOST]
    assert not _records(caplog, UNREAD_ACTION)


@pytest.mark.parametrize("shared", [False, True], ids=["own_connection", "run_connection"])
@pytest.mark.parametrize("number", [2, 4], ids=["middle", "last"])
def test_a_range_answered_with_a_referral_is_the_referral_refusal(wire, caplog, number, shared):
    """A range search is a search like every other: a referral answer raises
    IAM-LDAP-17's fixed text and is not retried."""
    group = _serve(wire, RangedGroup(GROUP_DN, _members(7), size=2, faults={number: REFERRAL}))
    with caplog.at_level(logging.INFO, logger="app.services.ldap_service"):
        with pytest.raises(ldap_service.LdapUnavailableError) as raised:
            _fetch(shared)
    assert str(raised.value) == f"search: {ldap_service._REFERRAL_TEXT}"
    assert raised.value.__cause__ is None
    assert group.searches == number
    assert set(wire.opened_hosts) == {CONFIGURED_HOST}
    assert len(wire.opened_hosts) == 1


def test_a_transport_failure_mid_walk_restarts_the_read_once_and_reads_it_whole(wire):
    """On a run's live shared connection a dropped range search is retried once
    on a fresh connection (IAM-SYNC-17), from the group's own search."""
    group = _serve(wire, RangedGroup(GROUP_DN, _members(7), size=2, drop_at=frozenset({3})))
    entry = _fetch(shared=True)
    assert entry.member_dns == tuple(_members(7))
    assert group.searches == 3 + 4
    assert group.asked[2:] == [
        "member",
        "member;range=2-*",
        "member;range=4-*",
        "member;range=6-*",
    ]
    assert wire.opened_hosts == [CONFIGURED_HOST, CONFIGURED_HOST]


def test_a_transport_failure_on_a_private_connection_is_unavailable(wire):
    group = _serve(wire, RangedGroup(GROUP_DN, _members(7), size=2, drop_at=frozenset({3})))
    with pytest.raises(ldap_service.LdapUnavailableError) as raised:
        _fetch(shared=False)
    assert str(raised.value).startswith("group member range search failed: ")
    assert group.searches == 3


# ---------------------------------------------------------------------------
# The bound.
# ---------------------------------------------------------------------------


def test_a_group_whose_last_range_comes_with_the_bound_is_read_whole(wire, caplog):
    group = _serve(wire, RangedGroup(GROUP_DN, _members(BOUND), size=1, hard_stop=BOUND + 5))
    with caplog.at_level(logging.INFO, logger="app.services.ldap_service"):
        entry = ldap_service._fetch_group_sync(GROUP_DN)
    assert entry.member_dns == tuple(_members(BOUND))
    assert group.searches == BOUND
    assert group.asked[-1] == f"member;range={BOUND - 1}-*"
    assert not _records(caplog, BOUND_ACTION)


@pytest.mark.parametrize(
    "group",
    [
        pytest.param(
            lambda: RangedGroup(GROUP_DN, _members(BOUND + 1), size=1), id="one_range_past"
        ),
        pytest.param(lambda: RangedGroup(GROUP_DN, [], size=3, endless=True), id="never_ends"),
    ],
)
@pytest.mark.parametrize("shared", [False, True], ids=["own_connection", "run_connection"])
def test_a_read_that_does_not_end_within_the_bound_makes_the_group_unread(
    wire, caplog, group, shared
):
    scripted = group()
    scripted.hard_stop = BOUND + 5
    _serve(wire, scripted)
    with caplog.at_level(logging.INFO, logger="app.services.ldap_service"):
        with pytest.raises(ldap_service.LdapUnavailableError) as raised:
            _fetch(shared)
    assert str(raised.value) == f"group member read did not end within {BOUND} range searches"
    assert raised.value.__cause__ is None
    # Exactly the bound, once: the error is not retried on the shared connection.
    assert scripted.searches == BOUND
    assert wire.opened_hosts == [CONFIGURED_HOST]
    bound = _records(caplog, BOUND_ACTION)
    assert [(r.levelname, r.getMessage(), r.max_searches) for r in bound] == [
        (
            "ERROR",
            "LDAP group member list reached its range search bound before the directory ended it",
            BOUND,
        )
    ]
    assert bound[0].values_read == BOUND * scripted.size
    _assert_no_directory_text(bound)


def test_a_restarted_read_sends_at_most_two_bounds(wire):
    """The bound is per read: a transport failure on the shared connection
    restarts the read once (IAM-SYNC-17), so one fetch sends at most 2,000
    searches; here 999 answered, the 1,000th dropped, then a whole bound."""
    group = _serve(
        wire,
        RangedGroup(
            GROUP_DN, [], size=2, endless=True, hard_stop=2 * BOUND + 5, drop_at=frozenset({BOUND})
        ),
    )
    with pytest.raises(ldap_service.LdapUnavailableError) as raised:
        _fetch(shared=True)
    assert str(raised.value) == f"group member read did not end within {BOUND} range searches"
    assert group.searches == 2 * BOUND
    assert group.asked[BOUND - 1] == "member"


def test_the_ranged_group_double_stops_a_read_with_no_bound():
    """The double's own guarantee, which the bound tests rely on to fail rather
    than spin when the bound is gone."""
    group = RangedGroup(GROUP_DN, [], size=1, endless=True, hard_stop=2)
    group.answer(GROUP_DN, 0, ["cn", "member"])
    group.answer(GROUP_DN, 0, ["member;range=1-*"])
    with pytest.raises(RunawayRangeError):
        group.answer(GROUP_DN, 0, ["member;range=2-*"])


# ---------------------------------------------------------------------------
# Parity with ldap3's own walk on an honest directory: the same members, in the
# same searches.
# ---------------------------------------------------------------------------


def _ldap3_walks_the_ranges(monkeypatch) -> None:
    """Turn the library's own walk back on in what _build_connection built, as
    it ran before IAM-LDAP-18."""
    build = ldap_service._build_connection

    def build_with_ldap3_ranges(**kwargs):
        conn = build(**kwargs)
        conn.auto_range = True
        conn.empty_attributes = True
        return conn

    monkeypatch.setattr(ldap_service, "_build_connection", build_with_ldap3_ranges)


@pytest.mark.parametrize(("count", "size"), [(3001, 1500), (7, 2), (3, 5)])
def test_an_honest_group_reads_the_members_and_searches_ldap3_would(wire, monkeypatch, count, size):
    ours = _serve(wire, RangedGroup(GROUP_DN, _members(count), size=size))
    read_here = ldap_service._fetch_group_sync(GROUP_DN)

    _ldap3_walks_the_ranges(monkeypatch)
    theirs = _serve(wire, RangedGroup(GROUP_DN, _members(count), size=size))
    read_by_ldap3 = ldap_service._fetch_group_sync(GROUP_DN)

    assert read_here == read_by_ldap3
    assert read_here.member_dns == tuple(_members(count))
    assert ours.asked == theirs.asked
    assert ours.searches == theirs.searches


def test_ldap3s_own_walk_reads_a_failed_range_as_the_end(wire, monkeypatch):
    """What the parity above would hide: with the library's walk, a range that
    fails ends the list there and the read succeeds with what came before."""
    _ldap3_walks_the_ranges(monkeypatch)
    _serve(wire, RangedGroup(GROUP_DN, _members(7), size=2, faults={3: BUSY_NO_ENTRY}))
    entry = ldap_service._fetch_group_sync(GROUP_DN)
    assert entry.member_dns == tuple(_members(4))


def test_ldap3s_own_walk_raises_index_error_on_an_answer_with_no_range(wire, monkeypatch):
    """And an answer with no range raises IndexError inside the library's walk,
    which is no LDAPException: here that answer is MEMBER_RANGE_NO_RANGE."""
    _ldap3_walks_the_ranges(monkeypatch)
    _serve(wire, RangedGroup(GROUP_DN, _members(7), size=2, faults={3: NO_RANGE}))
    with pytest.raises(IndexError):
        ldap_service._fetch_group_sync(GROUP_DN)


# ---------------------------------------------------------------------------
# Every other attribute auth reads: refused in ranges, never read as empty.
# ---------------------------------------------------------------------------

_IN_RANGES = ldap_service._ATTRIBUTE_IN_RANGES_TEXT


def _answer_entries(directory, entry_for) -> None:
    """Answer every search with entry_for(base, scope)'s entry, then success,
    at most 10 searches: a client that kept asking for the rest of a range
    (ldap3's own walk asks again and again for a range that ends in a number)
    fails the test with RunawayRangeError instead of spinning."""
    searches = 0

    def answer(base, scope, attributes):
        nonlocal searches
        searches += 1
        if searches > 10:
            raise RunawayRangeError(f"search {searches} past the hard stop 10")
        return [search_entry(*entry_for(base, scope)), search_done()]

    directory.script(CONFIGURED_HOST).search_attributes = answer


async def _login():
    return await ldap_service.bind_user("alice", USER_PASSWORD)


async def _resolve():
    return await ldap_service.resolve_members([ALICE_DN])


async def _present():
    return await ldap_service.present_emails()


async def _group():
    return await ldap_service.fetch_group(GROUP_DN)


_RANGED_ATTRIBUTES = {
    "login_email": (_login, {"mail;range=0-*": ["alice@example.com"], "uid": ["alice"]}),
    "login_username": (_login, {"mail": ["alice@example.com"], "uid;range=0-*": ["alice"]}),
    "resolution_email": (_resolve, {"mail;range=0-*": ["alice@example.com"], "uid": ["alice"]}),
    "resolution_username": (_resolve, {"mail": ["alice@example.com"], "uid;range=0-*": ["a"]}),
    "enumeration_email": (_present, {"mail;range=0-1": ["a@example.com", "b@example.com"]}),
    # The enumeration reads the username only of an entry whose email is not text.
    "enumeration_username": (_present, {"mail": [b"\xff"], "uid;range=0-*": ["alice"]}),
    "group_name": (_group, {"cn;range=0-*": ["herd-eng"], "member": [ALICE_DN]}),
}


@pytest.mark.parametrize(
    ("call", "attributes"), _RANGED_ATTRIBUTES.values(), ids=_RANGED_ATTRIBUTES.keys()
)
async def test_an_attribute_answered_in_ranges_is_refused_never_read_as_empty(
    wire, call, attributes
):
    _answer_entries(wire, lambda base, scope: (ALICE_DN, attributes))
    with pytest.raises(ldap_service.LdapUnavailableError) as raised:
        await call()
    assert str(raised.value) == _IN_RANGES
    assert raised.value.__cause__ is None
    # Login refuses before any user bind: only the service account bound.
    assert [b.dn for b in wire.binds] == [SERVICE_DN]


async def test_the_same_attributes_answered_whole_are_read(wire):
    """The refusal above is the range's alone."""
    _answer_entries(
        wire,
        lambda base, scope: (ALICE_DN, {"mail": ["alice@example.com"], "uid": ["alice"]}),
    )
    identity = await _login()
    assert identity == ldap_service.LdapIdentity(
        username="alice", email="alice@example.com", dn=ALICE_DN
    )
    (resolution,) = await _resolve()
    assert resolution.identity == identity
    assert set(await _present()) == {"alice@example.com"}


# ---------------------------------------------------------------------------
# Every connection auth builds turns the library's walk and its back-fill off.
# ---------------------------------------------------------------------------


def _open_service(_directory):
    ldap_service._close_connection(ldap_service._open_service_connection())


def _open_run_connection(_directory):
    holder = ldap_service.RunConnection()
    holder.get()
    holder.close()


def _user_bind(_directory):
    assert ldap_service._bind_as_user(ALICE_DN, USER_PASSWORD) is True


_CONNECTION_KINDS = {
    "service_connection": _open_service,
    "run_connection": _open_run_connection,
    "user_bind": _user_bind,
}


@pytest.mark.parametrize("open_kind", _CONNECTION_KINDS.values(), ids=_CONNECTION_KINDS.keys())
def test_every_connection_kind_reads_no_range_by_itself(wire, open_kind):
    open_kind(wire)
    (conn,) = wire.connections
    assert conn.auto_range is False
    assert conn.empty_attributes is False


def test_a_group_search_with_no_entry_is_still_a_dangling_group(wire):
    """Success with no entry for the group's own search is the group not
    existing (IAM-SYNC-2, dangling); a range search after it that answers so is
    `no_entry` (the matrix above). The first search keeps its own reading."""
    _scripted(wire, [[search_done(RESULT_SUCCESS)]])
    assert ldap_service._fetch_group_sync(GROUP_DN) is None
