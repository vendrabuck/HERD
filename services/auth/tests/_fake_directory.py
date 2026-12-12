"""A scripted stand-in for ldap3's `Connection`, for the LDAP login path (issue #1403).

`ldap_service` builds every connection through its module attribute `Connection`
(and `Server`), so a test replaces that attribute with `FakeDirectory.connection`
and scripts what the directory does in each phase of a login:

- the service connection (the one whose `user` is the configured bind DN, or
  None for an anonymous bind): StartTLS, the bind, then the user search;
- the user connection (any other `user`): StartTLS, then the bind with the
  submitted password.

Each phase is scripted as an outcome, never as a classification: a bind is a
result code (0 is success) or an exception to raise, and a search is a result
code plus entries or an exception. Whether an outcome means "refused" or "could
not be asked" is decided by `ldap_service` alone; this fake only plays the
directory, so it cannot implement the behavior under test.

Limits, so no test leans on them for input-dependent behavior:

- `bind()` skips everything ldap3 does on the client before a bind is sent, SASLprep
  of the password above all (`validate_simple_password` raises `LDAPSASLPrepError`
  for a tab, a NUL, a private-use character, and more). A test whose answer depends
  on the submitted password or username uses the real ldap3 `MOCK_SYNC` directory
  in tests/_mock_directory.py instead; the tests here use plain ASCII passwords.
- `search()` returns what ldap3 returns (`Connection.search`: True whenever the
  response holds an entry, whatever the result code), so a non-success code that
  comes with entries (sizeLimitExceeded, timeLimitExceeded) still reads as a match.
  It returns the scripted entries whatever `size_limit` asked for, as a directory
  that ignores the client's limit would; `searches` records what was asked.

`EndlessPagedListing` (issue #2020) is a second stand-in, for the sweep's paged
enumerations: a listing that keeps sending a paging cookie, with a hard stop that
fails the test, so a walk with no page bound ends instead of spinning.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ldap3.core.results import RESULT_SUCCESS

# The DN `_search_user` finds and the user bind is attempted as.
USER_DN = "CN=alice,OU=Users,DC=example,DC=com"


class _Attribute:
    def __init__(self, values: list[str]) -> None:
        self.values = values


class FakeEntry:
    """An ldap3 Entry as `_search_user` reads it: `entry_dn`, `in`, `[attr].values`, and
    `entry_attributes`, the attribute names (ldap_service looks for a ranged one)."""

    def __init__(self, dn: str, attrs: dict[str, list[str]]) -> None:
        self.entry_dn = dn
        self._attrs = attrs

    def __contains__(self, attr: str) -> bool:
        return attr in self._attrs

    @property
    def entry_attributes(self) -> list[str]:
        return list(self._attrs)

    def __getitem__(self, attr: str) -> _Attribute:
        return _Attribute(self._attrs[attr])


def alice_entry(mail: list[str] | None = None) -> FakeEntry:
    return FakeEntry(
        USER_DN,
        {"mail": ["alice@example.com"] if mail is None else mail, "sAMAccountName": ["alice"]},
    )


@dataclass
class FakeDirectory:
    """What the directory does in each phase; the defaults are a successful login."""

    service_dn: str | None
    # A result code (0 binds), or an exception instance raised by bind().
    service_bind: int | BaseException = RESULT_SUCCESS
    # Raised by start_tls() on the service connection, when set.
    service_start_tls: BaseException | None = None
    # (result code, entries), or an exception instance raised by search().
    search: tuple[int, list[FakeEntry]] | BaseException = field(
        default_factory=lambda: (RESULT_SUCCESS, [alice_entry()])
    )
    # A result code (0 binds), or an exception instance raised by bind().
    user_bind: int | BaseException = RESULT_SUCCESS
    # Raised by start_tls() on the user connection, when set.
    user_start_tls: BaseException | None = None
    # Every connection built, in order, with the keyword arguments it was built with.
    built: list[dict] = field(default_factory=list)
    # Every password a user bind was attempted with.
    user_bind_passwords: list[str] = field(default_factory=list)
    # The keyword arguments of every search, in order (size_limit among them).
    searches: list[dict] = field(default_factory=list)

    def connection(self, _server, **kwargs) -> _FakeConnection:
        self.built.append(kwargs)
        return _FakeConnection(self, kwargs)


class _FakeConnection:
    def __init__(self, directory: FakeDirectory, kwargs: dict) -> None:
        self._directory = directory
        self._user = kwargs.get("user")
        self._password = kwargs.get("password")
        self._is_service = self._user == directory.service_dn
        self.result: dict | None = None
        self.entries: list[FakeEntry] = []
        self.socket = None

    def start_tls(self) -> bool:
        error = (
            self._directory.service_start_tls
            if self._is_service
            else self._directory.user_start_tls
        )
        if error is not None:
            raise error
        return True

    def bind(self) -> bool:
        if not self._is_service:
            self._directory.user_bind_passwords.append(self._password)
        outcome = self._directory.service_bind if self._is_service else self._directory.user_bind
        if isinstance(outcome, BaseException):
            raise outcome
        self.result = {"result": outcome, "description": f"code {outcome}"}
        return outcome == RESULT_SUCCESS

    def search(self, **kwargs) -> bool:
        self._directory.searches.append(kwargs)
        outcome = self._directory.search
        if isinstance(outcome, BaseException):
            raise outcome
        code, entries = outcome
        self.result = {"result": code, "description": f"code {code}"}
        self.entries = list(entries)
        # ldap3: `True if searchResDone and len(response) > 0`, whatever the code.
        return bool(entries)

    def unbind(self) -> bool:
        return True


# The paged-results control's OID, the key ldap3 files the control under.
PAGED_RESULTS_OID = "1.2.840.113556.1.4.319"


class RunawayListingError(AssertionError):
    """Raised by `EndlessPagedListing` past its hard stop. It is not an ldap3
    exception, so `ldap_service` never classifies it: it leaves the code under
    test as a failure of the test, and a walk with no page bound ends there
    instead of spinning."""


@dataclass
class EndlessPagedListing:
    """A directory whose paged listing never ends (issue #2020): every search
    succeeds with one entry and a paging cookie, fresh on each page unless
    `cookie` fixes it. Install `connection` as `ldap_service.Connection`; every
    connection it builds shares this one script, as one directory would.

    `hard_stop` is the most searches it answers; the next one raises
    `RunawayListingError`, so a missing bound fails the test at once.
    `end_after`, when set, makes that page's cookie empty, so the listing ends
    there (a long listing that does end). A page in `empty_pages` holds no
    entry but still carries its cookie. `fail_at` maps a search attempt's
    number (counting every attempt, the failed ones too, from 1) to an
    exception that attempt raises instead of answering; a failed attempt sends
    no page, so it is not in `sent_cookies` and does not advance the pages."""

    hard_stop: int
    end_after: int | None = None
    cookie: bytes | None = None
    empty_pages: frozenset[int] = frozenset()
    fail_at: dict[int, BaseException] = field(default_factory=dict)
    # The paged_cookie each answered search sent, in order (None on a first page).
    sent_cookies: list[bytes | None] = field(default_factory=list)
    # Every search attempt, answered or failed.
    attempts: int = 0

    def connection(self, _server, **_kwargs) -> _PagedConnection:
        return _PagedConnection(self)


class _PagedConnection:
    def __init__(self, listing: EndlessPagedListing) -> None:
        self._listing = listing
        self.result: dict | None = None
        self.entries: list[FakeEntry] = []
        self.socket = None

    def start_tls(self) -> bool:
        return True

    def bind(self) -> bool:
        self.result = {"result": RESULT_SUCCESS, "description": "success"}
        return True

    def search(self, *, paged_cookie=None, **_kwargs) -> bool:
        listing = self._listing
        listing.attempts += 1
        if listing.attempts in listing.fail_at:
            raise listing.fail_at[listing.attempts]
        page = len(listing.sent_cookies) + 1
        if page > listing.hard_stop:
            raise RunawayListingError(f"search {page} past the hard stop {listing.hard_stop}")
        listing.sent_cookies.append(paged_cookie)
        self.entries = (
            []
            if page in listing.empty_pages
            else [
                FakeEntry(
                    f"CN=user{page},OU=Users,DC=example,DC=com",
                    {"mail": [f"user{page}@example.com"], "sAMAccountName": [f"user{page}"]},
                )
            ]
        )
        if listing.end_after is not None and page >= listing.end_after:
            cookie = b""
        else:
            cookie = listing.cookie if listing.cookie is not None else f"page-{page}".encode()
        self.result = {
            "result": RESULT_SUCCESS,
            "description": "success",
            "controls": {PAGED_RESULTS_OID: {"value": {"size": 0, "cookie": cookie}}},
        }
        return True

    def unbind(self) -> bool:
        return True
