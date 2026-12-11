"""LDAP / Active Directory bind support for the auth service.

Flow (when settings.auth_method == "ldap"):

1. Open a connection to settings.ldap_server_url with TLS as configured, and
   to no other server: auth follows no referral (IAM-LDAP-17).
2. Bind as the service account (settings.ldap_bind_dn + bind_password).
3. Search settings.ldap_user_base_dn with the configured filter to resolve the
   full user DN and the email/username attributes. Exactly one entry must
   match; a name that matches more is refused without a bind (issue #1447).
4. Open a second connection and bind as that user DN with the submitted
   password. Success here is proof the password is correct.

Beyond login binds, this module is the directory client for the ADR 0011
group sync (docs/design/0011-ldap-group-sync.md): group entry fetch, member
DN resolution, and the email-keyed user presence search. Every caller needs
to distinguish "the directory answered" from "the directory could not be
asked" (proves nothing), so every client function raises LdapUnavailableError
on the latter. The login path (bind_user) does too since issue #1403: None is
the directory's refusal of a login (401), the error is an outage (503).

Blocking ldap3 calls are dispatched to a worker thread so they do not stall
the event loop.
"""

from __future__ import annotations

import functools
import logging
import ssl
import string
import unicodedata
from collections.abc import Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass

import anyio
from ldap3 import BASE, DEREF_ALWAYS, NONE, SIMPLE, SUBTREE, Connection, Server, Tls
from ldap3.core.exceptions import (
    LDAPCommunicationError,
    LDAPException,
    LDAPInvalidDnError,
    LDAPPasswordIsMandatoryError,
    LDAPSASLPrepError,
    LDAPStartTLSError,
)
from ldap3.core.results import (
    RESULT_INVALID_DN_SYNTAX,
    RESULT_NO_SUCH_OBJECT,
    RESULT_REFERRAL,
    RESULT_SIZE_LIMIT_EXCEEDED,
    RESULT_SUCCESS,
)
from ldap3.operation.search import NOT as SEARCH_NOT
from ldap3.operation.search import OR as SEARCH_OR
from ldap3.operation.search import parse_filter, search_operation
from ldap3.protocol.sasl.sasl import validate_simple_password
from ldap3.utils.conv import escape_filter_chars
from ldap3.utils.dn import safe_dn

from app.config import Settings, settings
from app.models.user import User

logger = logging.getLogger(__name__)


def _build_tls() -> Tls:
    """Build the TLS config for LDAP connections, validating server certificate.

    Validates the directory server's certificate by default: both SIMPLE binds
    below (service-account and user credentials) transmit passwords on the wire,
    so an unvalidated certificate lets an active network attacker MITM the
    connection and harvest credentials. ldap3's bare Tls() defaults to
    CERT_NONE, a dangerous default for password-carrying connections; validation
    is explicitly set here. Disabling validation (ldap_tls_validate=False) is an
    opt-in escape hatch for lab directories behind self-signed certs and logs a
    warning; production deployments should use a real CA cert or
    ldap_ca_cert pointing to a private CA bundle. This function is not
    authentication itself but a prerequisite that prevents credential leaks.
    """
    if not settings.ldap_tls_validate:
        logger.warning(
            "LDAP TLS certificate validation is DISABLED; the connection is "
            "vulnerable to man-in-the-middle credential capture. Set "
            "ldap_tls_validate=True (and ldap_ca_cert for a private CA).",
            extra={"action": "ldap_tls_validation_disabled"},
        )
        return Tls(validate=ssl.CERT_NONE)
    return Tls(
        validate=ssl.CERT_REQUIRED,
        version=ssl.PROTOCOL_TLS_CLIENT,
        ca_certs_file=settings.ldap_ca_cert or None,
    )


class LdapUnavailableError(Exception):
    """The directory could not be asked: bind failure, timeout, or LDAP error.

    Callers must treat this as proving nothing about the queried entry; per
    ADR 0011 an error is never absence, so fail-closed consumers skip the
    affected work and defer convergence rather than acting on it.
    """


@dataclass(frozen=True)
class LdapIdentity:
    """A directory identity. username is None only from a login whose entry has
    no usable username and whose login name cannot stand in (IAM-LDAP-11): a
    returning user, found by email, still signs in, and only provisioning a new
    account needs a username (auth_service._authenticate_ldap). Member
    resolution never returns one without a username (missing_username)."""

    username: str | None
    email: str
    dn: str


@dataclass(frozen=True)
class LdapGroupEntry:
    """A directory group entry: its DN, display name, and member DNs.

    fetch_group proves existence, not group-ness: a non-group entry an admin
    typo'd a mapping onto resolves with an empty member_dns, exactly like an
    AD-style empty group. Attribute PRESENCE is deliberately not modeled: an
    entry without the member attribute reads as no members, so emptiness of
    member_dns is the only observable signal, and mapping validation warns on
    it (decision with vendra 2026-08-12: accept with warning, never refuse).
    A member attribute the directory answered in ranges is read whole or not
    at all (IAM-LDAP-18, _member_values), never as empty.

    unreadable_members counts the member values that are not text (issue
    #1448, IAM-LDAP-15): they name no DN HERD can look up, so they are not in
    member_dns, and the reconciler records each as a `not_text` member skip,
    which suppresses the group's removals for the pass (IAM-SYNC-5).
    """

    dn: str
    name: str
    member_dns: tuple[str, ...]
    unreadable_members: int = 0


class PresentEmails(frozenset):
    """The enumerated emails (a frozenset of the lowercased text values) plus
    what the enumeration could not read (issue #1448, IAM-LDAP-15,
    IAM-SWEEP-10):

    - unreadable_entries: entries with at least one email value that is not
      text. Such an entry is a person the directory still lists, and one of
      their addresses cannot be read, so it may be the one a HERD account
      holds: that account must not be treated as absent.
    - held_usernames: the casefolded username values (LDAP_USERNAME_ATTRIBUTE,
      text by the same rule) of those entries, so the sweep can hold back only
      the matching accounts.
    - unidentified_entries: those of them with no username value that is text
      either; one such entry holds back the whole sweep.
    """

    unreadable_entries: int
    unidentified_entries: int
    held_usernames: frozenset[str]

    def __new__(
        cls,
        emails=(),
        unreadable_entries: int = 0,
        *,
        unidentified_entries: int = 0,
        held_usernames=frozenset(),
    ):
        instance = super().__new__(cls, emails)
        instance.unreadable_entries = unreadable_entries
        instance.unidentified_entries = unidentified_entries
        instance.held_usernames = frozenset(held_usernames)
        return instance


# skip_reason vocabulary for LdapMemberResolution; the reconciler persists
# these strings in ldap_sync_runs.detail, so treat them as a small API.
MEMBER_SKIP_NOT_FOUND = "not_found"
MEMBER_SKIP_MISSING_EMAIL = "missing_email"
MEMBER_SKIP_MISSING_USERNAME = "missing_username"
# A member value of the group's member attribute that is not text (issue #1448).
MEMBER_SKIP_NOT_TEXT = "not_text"


@dataclass(frozen=True)
class LdapMemberResolution:
    """Outcome of resolving one member DN to a HERD-usable identity.

    identity is None when the directory PROVED the member unusable (entry
    gone, or present without the email/username attributes JIT provisioning
    requires); skip_reason then says why. A directory error never produces
    a resolution; it raises LdapUnavailableError instead.
    """

    identity: LdapIdentity | None
    skip_reason: str | None = None


# A black-holed directory (firewall DROP, lost route) otherwise stalls each
# connect for the OS TCP timeout (about 2 minutes on Linux) and can stall an
# established connection indefinitely; both bounds keep the failure inside
# the prompt raise-LdapUnavailableError path instead.
_CONNECT_TIMEOUT_SECONDS = 10
_RECEIVE_TIMEOUT_SECONDS = 30

# The text of the LdapUnavailableError an answer that was a referral raises
# (IAM-LDAP-17): fixed, so no URI or host from the answer reaches a log line, a
# sync run's detail, or a response.
_REFERRAL_TEXT = "the directory answered with a referral, which auth does not follow"


def _build_server() -> Server:
    """The ONE place an ldap3 Server is built (IAM-LDAP-17; a guard test fails
    on a Server( call anywhere else in services/auth/app).

    allowed_referral_hosts=[]: no host is a referral target, so ldap3 never
    opens a connection to a server a referral names.
    _build_connection's auto_referrals=False says the same from the connection
    side; each is enough on its own, and tests pin each one alone.
    """
    use_tls = settings.ldap_use_tls
    # ldap3 auto-negotiates TLS for ldaps:// URLs; for plain ldap:// with
    # use_tls=True we rely on the Connection.start_tls() call below. The Tls
    # object validates the server certificate by default (see _build_tls).
    # get_info=NONE: with ALL, ldap3 follows every bind with a rootDSE search
    # plus a full subschema fetch (hundreds of KB on AD), and nothing in this
    # module reads server.info or server.schema.
    tls = _build_tls() if use_tls else None
    return Server(
        settings.ldap_server_url,
        get_info=NONE,
        tls=tls,
        connect_timeout=_CONNECT_TIMEOUT_SECONDS,
        allowed_referral_hosts=[],
    )


def _build_connection(*, user: str | None, password: str | None, authentication) -> Connection:
    """The ONE place an ldap3 Connection is built (IAM-LDAP-17), on a server
    from _build_server; every connection auth opens, the service connection,
    a run's shared connection, and the user bind, comes from here (a guard test
    fails on a Connection( call anywhere else in services/auth/app).

    auto_referrals=False: an answer that names another server is returned to
    the caller as it came (result code referral), never repeated there; the
    callers read it as the directory being unavailable (_refuse_referral).
    Search result references are not followed either way (ldap3's synchronous
    search never follows them); conn.entries holds the entries alone.

    auto_range=False and return_empty_attributes=False (IAM-LDAP-18): an
    attribute the directory answers in ranges (`member;range=0-1499`) reaches
    the caller as it came, under its ranged name. ldap3 sends no further
    search of its own for the rest of it; the group member read walks the
    ranges itself (_member_values), and every other attribute read refuses one
    (_attr_values). ldap3 back-fills no requested attribute the answer lacks:
    with auto_range off, its back-fill step deletes the plain attribute of
    every ranged one and raises KeyError when that attribute was not asked
    for, which every range search after the first would hit.
    """
    return Connection(
        _build_server(),
        user=user,
        password=password,
        authentication=authentication,
        auto_bind=False,
        read_only=True,
        receive_timeout=_RECEIVE_TIMEOUT_SECONDS,
        auto_referrals=False,
        auto_range=False,
        return_empty_attributes=False,
    )


def _log_referral(operation: str) -> None:
    """One WARNING of fixed text for an answer that was a referral: the
    operation code only, never the referral's URI, host, or any directory text."""
    logger.warning(
        "LDAP answer was a referral to another server, which auth does not follow",
        extra={"action": "ldap_referral_not_followed", "operation": operation},
    )


def _refuse_referral(conn: Connection, operation: str) -> None:
    """Raise LdapUnavailableError when the operation just run on conn was
    answered with a referral (IAM-LDAP-17), with fixed text and one WARNING
    (_log_referral). Nothing follows the referral, so the directory gave no
    answer for the operation: it is unavailable for it, never an empty answer.
    The error has no __cause__, so a run's shared connection never retries it
    (_is_transport_failure)."""
    if (conn.result or {}).get("result") != RESULT_REFERRAL:
        return
    _log_referral(operation)
    raise LdapUnavailableError(f"{operation}: {_REFERRAL_TEXT}")


def _start_tls_and_bind(conn: Connection) -> bool:
    """StartTLS when the configuration asks for it, then the bind; returns
    what bind() returns. A StartTLS answered with a referral raises
    LdapUnavailableError (_refuse_referral); any other StartTLS failure raises
    LDAPStartTLSError, which the caller converts.

    Both run with ldap3's pyasn1 decoder: ldap3's fast decoder (the one
    every search on this connection uses) raises
    KeyError on a bind or StartTLS answer that carries a referral list, where
    pyasn1 reads it, so that answer reaches the caller as its result code
    (IAM-LDAP-17). A bind and a StartTLS are one small answer each, so the
    slower decoder costs nothing that matters.
    """
    conn.fast_decoder = False
    try:
        if settings.ldap_use_tls and not settings.ldap_server_url.lower().startswith("ldaps://"):
            try:
                conn.start_tls()
            except LDAPStartTLSError:
                # A StartTLS answered with a referral is one more answer that
                # names another server: unavailable, with the fixed text.
                _refuse_referral(conn, "start_tls")
                raise
        return conn.bind()
    finally:
        conn.fast_decoder = True


def _close_connection(conn: Connection) -> None:
    """Unbind and ensure the raw socket is closed, swallowing errors.

    ldap3's failed-connect path (_open_socket) abandons its created socket
    without closing it, and unbind() on a never-opened connection does not
    close it either; left to the GC it surfaces a ResourceWarning, which the
    root filterwarnings=error config turns into a failure in whatever test
    runs next. A clean unbind sets conn.socket to None, so the extra close
    never double-closes.
    """
    try:
        conn.unbind()
    except Exception:
        pass
    sock = getattr(conn, "socket", None)
    if sock is not None:
        try:
            sock.close()
        except Exception:
            pass


def _open_service_connection(require_service_account: bool = False) -> Connection:
    """Build, TLS-negotiate, and bind a service-account-bound read-only
    connection; the caller owns closing it (via _close_connection).

    Raises LdapUnavailableError when the connection cannot be established
    (missing configuration, malformed server URL, TLS or transport failure,
    service-account bind refused).

    require_service_account: the sync-facing callers set True so an empty
    ldap_bind_dn raises instead of silently falling back to an anonymous
    bind. Against a directory whose ACLs deny anonymous reads, the denial
    surfaces as noSuchObject, which would convert a pure credentials
    misconfiguration into false "proven absence"; the login path keeps the
    anonymous fallback it has always had.

    Extracted from _service_connection (issue #513 item 3) so the run-scoped
    shared connection (RunConnection/run_connection below) can hold one
    bound Connection open across many calls instead of only ever inside a
    single `with` block; _service_connection itself is now a thin wrapper
    that opens via this function and closes via _close_connection.
    """
    if not settings.ldap_server_url:
        raise LdapUnavailableError("LDAP is not configured (ldap_server_url is empty)")
    if require_service_account and not settings.ldap_bind_dn:
        raise LdapUnavailableError(
            "group sync requires a service-account bind (ldap_bind_dn is empty)"
        )
    try:
        # Server() raises LDAPException subclasses at construction for a
        # malformed URL (bad scheme, invalid port), so it must sit inside
        # the converting try or the sync-facing contract leaks raw ldap3
        # exceptions.
        conn = _build_connection(
            user=settings.ldap_bind_dn or None,
            password=settings.ldap_bind_password or None,
            authentication=SIMPLE if settings.ldap_bind_dn else None,
        )
    except LDAPException as exc:
        raise LdapUnavailableError(f"LDAP connection setup failed: {exc}") from exc
    try:
        try:
            if not _start_tls_and_bind(conn):
                _refuse_referral(conn, "service_bind")
                logger.warning(
                    "LDAP service-account bind failed",
                    extra={"action": "ldap_bind_failure", "dn": settings.ldap_bind_dn},
                )
                raise LdapUnavailableError("service-account bind failed")
        except LDAPException as exc:
            raise LdapUnavailableError(f"LDAP connection failed: {exc}") from exc
    except BaseException:
        # Bind/start_tls failed (or the caller was cancelled mid-bind): a
        # partially-opened socket must never leak past this function,
        # exactly matching _service_connection's original single try/finally
        # that wrapped both the bind phase and the yield.
        _close_connection(conn)
        raise
    return conn


@contextmanager
def _service_connection(require_service_account: bool = False):
    """Yield a service-account-bound read-only connection.

    Raises LdapUnavailableError when the connection cannot be established
    (see _open_service_connection). The connection is unbound on exit.
    """
    conn = _open_service_connection(require_service_account)
    try:
        yield conn
    finally:
        _close_connection(conn)


class RunConnection:
    """Holds one lazily-opened, service-account-bound connection shared by
    every fetch_group/resolve_members/present_emails/disabled_emails call a
    caller explicitly threads it into for the duration of one reconciler
    run (issue #513 items 2/3/7): a run with N mapped groups plus a
    deactivation sweep pays ONE connect+TLS+bind cycle instead of one per
    call.

    EXPLICIT, not global (issue #513 item 2, replacing the module-global
    design its first cut used): the holder is created by run_connection()
    and passed by the caller into each function's own optional keyword
    parameter. A concurrent, unrelated caller (e.g. the mapping-validation
    router's fetch_group call, running on its own asyncio task while a
    reconciler run is in flight) simply never receives this object, so it
    always gets a private, call-scoped connection and can never observe or
    disturb the run's shared socket. This makes the safety argument
    structural (an object reference must be deliberately passed) rather
    than an invariant owned by another module (the old design's "the sole
    caller already serializes every run" comment, which a second caller of
    fetch_group could silently violate without either module noticing).

    Not thread-safe against concurrent use of the SAME holder instance;
    that is fine because a holder is used only by the single async task
    that created it via run_connection(), which awaits each
    fetch_group/resolve_members/etc. call sequentially, never concurrently.
    """

    def __init__(self) -> None:
        self._conn: Connection | None = None

    @property
    def has_connection(self) -> bool:
        """True once a connection has actually been opened. Lets a caller
        skip a to_thread dispatch to close a holder that never opened
        anything (issue #513 item 10), and lets the retry-scope check
        (item 4) distinguish an already-live connection from an initial
        open/bind attempt."""
        return self._conn is not None

    def get(self) -> Connection:
        if self._conn is None:
            self._conn = _open_service_connection(require_service_account=True)
        return self._conn

    def reconnect(self) -> Connection:
        """Close whatever is open (if anything) and open fresh. Composed
        from close() + get() (issue #513 item 10) rather than duplicating
        the open call."""
        self.close()
        return self.get()

    def close(self) -> None:
        if self._conn is not None:
            _close_connection(self._conn)
            self._conn = None


@asynccontextmanager
async def run_connection():
    """Open a run-scoped shared connection and yield its holder.

    Pass the yielded holder explicitly into fetch_group / resolve_members /
    present_emails / disabled_emails (each function's optional run_holder
    keyword) to share it; a call that omits run_holder always opens its
    own private, call-scoped connection, exactly as before item 3 existed
    (issue #513 item 2: no module-global switch, so this is safe to use
    concurrently with unrelated callers that never received this holder).

    A connection that drops mid-run and is retried is scoped narrowly (see
    _is_retryable_after_open below): only a transport-class failure
    (ldap3's LDAPCommunicationError family: a socket open/send/receive/close
    error) on a connection that was ALREADY live before the failing
    operation triggers one reconnect-and-retry; an initial open/bind
    failure, or a non-benign directory result code on a live connection,
    never retries and raises LdapUnavailableError immediately, exactly like
    the non-shared path always has. This keeps per-group skip behavior on a
    genuine, persistent outage unchanged; the only observable difference is
    a TRANSIENT communication drop, which sharing a connection across
    mappings introduces as a new correlated-failure surface a private
    per-call connection never had, and which the one-time reconnect
    neutralizes (a mapping that would have failed only because an EARLIER
    mapping's call happened to kill the shared socket now succeeds instead)
    rather than needlessly skipping that group's reconcile.

    The holder is always closed on exit, success or failure, off the event
    loop thread UNLESS nothing was ever opened (issue #513 item 10: a
    caller with no actual work, e.g. zero mappings and the deactivation
    sweep disabled, pays no to_thread dispatch at all).
    """
    holder = RunConnection()
    try:
        yield holder
    finally:
        if holder.has_connection:
            await anyio.to_thread.run_sync(holder.close)


# ---------------------------------------------------------------------------
# LDAP_USER_FILTER, the login search template (issue #1446, IAM-LDAP-14). The
# template is operator configuration, so a defect in it is the directory not
# being askable (503), never a refusal of the user (401) and never a 500.
# ---------------------------------------------------------------------------

USER_FILTER_SETTING = "LDAP_USER_FILTER"
# The one replacement field the template admits.
USER_FILTER_FIELD = "username"

# Defect codes (the `reason` of the ldap_user_filter_invalid log line).
USER_FILTER_UNBALANCED_BRACE = "unbalanced_brace"
USER_FILTER_UNKNOWN_FIELD = "unknown_field"
USER_FILTER_NO_FIELD = "no_username_field"
USER_FILTER_INVALID_FILTER = "invalid_filter"
USER_FILTER_TOO_LONG = "too_long"
USER_FILTER_OUTSIDE_VALUE = "username_outside_value"
USER_FILTER_NEGATED = "username_negated"
USER_FILTER_OR_BRANCH = "or_branch_without_username"

# A template longer than this is refused unread (a sane bound: real filters are
# well under 1 KB, and a 1 MB one cost seconds to check).
USER_FILTER_MAX_LENGTH = 4096

# The login names the template is checked with (never the submitted one, so the
# verdict depends on the template alone). Two plain alphanumeric probes find
# where {username} lands in the parse tree; the third holds every character
# escape_filter_chars escapes plus the characters of every filter operator, a
# space, and a non-ASCII letter, so a template whose parse a real name could
# change is refused. The probes are pinned by tests: the check is only as good
# as their makeup.
_USER_FILTER_PROBES = ("herdprobe7q3", "herdprobe2k9", "probe*()\\\x00 =~=>=<=:=,é")
# ldap3 strips white space from the edges of an assertion value, so a name with
# edge white space matches as its stripped form (as a directory's own matching
# rules treat insignificant spaces) and only the SHAPE of its tree is compared:
# the same tags, parents, keys, attribute descriptions, matching rules, and
# dnAttributes flags. A name that is white space alone would reshape a substring
# assertion into a presence filter, so login refuses it before any call
# (_bind_user_sync); this probe tests that non-blank edge white space cannot.
_USER_FILTER_SHAPE_PROBES = (" \u3000herdprobe4m6\t",)

_FILTER_VALUE_KEYS = ("value", "initial", "any", "final")
_FILTER_NAME_KEYS = ("attr", "matchingRule")


class LdapUserFilterError(ValueError):
    """LDAP_USER_FILTER cannot be used; `reason` is one of the USER_FILTER_* codes.

    The message describes the template's defect only: it never holds a login
    name, since the check never sees one.
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def render_user_filter(template: str, username: str) -> str:
    """The login search filter: template with every {username} replaced by the
    filter-escaped username (RFC 4515, ldap3's escape_filter_chars).

    Strict on purpose (issue #1446): the only replacement field is `{username}`,
    with no conversion (`!r`) and no format spec; `{{` and `}}` are a literal
    brace, as in str.format. Raises LdapUserFilterError for a single brace that
    is not doubled (USER_FILTER_UNBALANCED_BRACE), any other field, a positional
    or empty one (`{0}`, `{}`), and attribute or index access
    (`{username.__class__}`, `{username[0]}`) included (USER_FILTER_UNKNOWN_FIELD),
    and a template with no `{username}` at all, which would find the same entry
    for every login name (USER_FILTER_NO_FIELD). The username is inserted as
    text, never formatted, so nothing in it is interpreted. The ONE way the login
    filter is built; `user_filter_problem` adds the structural checks.
    """
    try:
        pieces = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise LdapUserFilterError(
            USER_FILTER_UNBALANCED_BRACE,
            f"{USER_FILTER_SETTING} has a single brace; write a literal brace as {{{{ or }}}}",
        ) from exc
    rendered: list[str] = []
    fields = 0
    for literal, field, spec, conversion in pieces:
        rendered.append(literal)
        if field is None:
            continue
        if field != USER_FILTER_FIELD or spec or conversion:
            raise LdapUserFilterError(
                USER_FILTER_UNKNOWN_FIELD,
                f"{USER_FILTER_SETTING} has a placeholder other than {{username}}; "
                "{username} is the only one, written exactly so",
            )
        fields += 1
        rendered.append(escape_filter_chars(username))
    if not fields:
        raise LdapUserFilterError(
            USER_FILTER_NO_FIELD,
            f"{USER_FILTER_SETTING} has no {{username}} placeholder, so it would find "
            "the same entry for every login name",
        )
    return "".join(rendered)


def _filter_nodes(rendered: str) -> list[tuple[int, int, int | None, dict]]:
    """The parse tree of a rendered filter, as ldap3 builds it for the search
    request (`search_operation`, the same parser and encoder), flattened in
    depth-first order to (index, tag, parent index, assertion) tuples. Iterative,
    so a deep filter cannot exhaust the stack here."""
    search_operation(
        "",
        rendered,
        SUBTREE,
        DEREF_ALWAYS,
        ["objectClass"],
        0,
        0,
        False,
        True,
        True,
        None,
        validator=None,
        check_names=True,
    )
    root = parse_filter(rendered, None, True, True, None, True)
    nodes: list[tuple[int, int, int | None, dict]] = []
    stack: list[tuple[object, int | None]] = [(root, None)]
    while stack:
        node, parent = stack.pop()
        index = len(nodes)
        nodes.append((index, node.tag, parent, dict(node.assertion or {})))
        stack.extend((child, index) for child in reversed(node.elements))
    return nodes


def _value_parts(assertion: dict) -> list[bytes]:
    parts: list[bytes] = []
    for key in _FILTER_VALUE_KEYS:
        value = assertion.get(key)
        if value is None:
            continue
        parts.extend(value if isinstance(value, list) else [value])
    return parts


def _tree_shape(nodes: list[tuple[int, int, int | None, dict]]) -> list[tuple]:
    """A parse tree without its assertion values: tag, parent, the assertion's
    keys, and its attribute description, matching rule, and dnAttributes."""
    return [
        (
            tag,
            parent,
            tuple(sorted(assertion)),
            tuple(assertion.get(key) for key in (*_FILTER_NAME_KEYS, "dnAttributes")),
        )
        for _index, tag, parent, assertion in nodes
    ]


def _structure_problem(template: str) -> tuple[str, str] | None:
    """Where {username} lands in the parsed filter, checked with the probes.

    Every render must parse to the same tree: the same tags and parents, the same
    attribute descriptions, matching rules, and dnAttributes flags, and assertion
    values that differ only by the probe (so no login name can add, remove, or
    move an assertion), the shape probes (_USER_FILTER_SHAPE_PROBES) must give
    the same shape, and the first probe may never sit in an attribute description
    or a matching rule (USER_FILTER_OUTSIDE_VALUE). The comparison and the
    attribute check overlap for every template known: escaping makes a name's
    characters literal, and the only characters ldap3 treats specially inside a
    value are the edge white space the shape probe covers (a name of white space
    alone, which would reshape `(uid=*{username})` into `(uid=*)`, is refused at
    login). The comparison is kept as the test of that property rather than an
    assumption of it; test_the_tree_comparison_catches_a_reshaping_name pins
    what it does with a name that would reshape. No `(!...)` may hold {username}
    (USER_FILTER_NEGATED: it would match every entry but the named one), and an
    `(|...)` that holds {username} must hold it in every branch
    (USER_FILTER_OR_BRANCH: a branch without it matches whatever the login name,
    so any name with that entry's password would sign in as it). With those, an
    entry matches only through an assertion whose value holds the login name.
    """
    probe = _USER_FILTER_PROBES[0]
    trees = [_filter_nodes(render_user_filter(template, name)) for name in _USER_FILTER_PROBES]
    base = trees[0]
    probe_bytes = probe.encode()
    for name, tree in zip(_USER_FILTER_PROBES[1:], trees[1:]):
        name_bytes = escape_filter_chars(name).encode()
        if len(tree) != len(base):
            return USER_FILTER_OUTSIDE_VALUE, "a login name can change the filter's structure"
        for (_, tag, parent, assertion), (_, other_tag, other_parent, other) in zip(base, tree):
            if (tag, parent) != (other_tag, other_parent) or set(assertion) != set(other):
                return USER_FILTER_OUTSIDE_VALUE, "a login name can change the filter's structure"
            for key in assertion:
                if key in _FILTER_VALUE_KEYS:
                    mine = assertion[key] if isinstance(assertion[key], list) else [assertion[key]]
                    theirs = other[key] if isinstance(other[key], list) else [other[key]]
                    expected = [part.replace(probe_bytes, name_bytes) for part in mine]
                    if expected != theirs:
                        return (
                            USER_FILTER_OUTSIDE_VALUE,
                            "a login name can change the filter's structure",
                        )
                elif assertion[key] != other[key]:
                    return USER_FILTER_OUTSIDE_VALUE, "{username} is not inside an assertion value"
    for name in _USER_FILTER_SHAPE_PROBES:
        if _tree_shape(_filter_nodes(render_user_filter(template, name))) != _tree_shape(base):
            return USER_FILTER_OUTSIDE_VALUE, "a login name can change the filter's structure"
    holds_probe: dict[int, bool] = {}
    for index, _tag, _parent, assertion in base:
        for key in _FILTER_NAME_KEYS:
            if probe.lower() in str(assertion.get(key) or "").lower():
                return USER_FILTER_OUTSIDE_VALUE, "{username} is not inside an assertion value"
        holds_probe[index] = any(probe_bytes in part for part in _value_parts(assertion))
    # Propagate "holds {username}" up the tree: children come after parents in
    # depth-first order, so walk it backwards.
    for index, _tag, parent, _assertion in reversed(base):
        if parent is not None and holds_probe[index]:
            holds_probe[parent] = True
    for index, tag, _parent, _assertion in base:
        if not holds_probe[index]:
            continue
        children = [child for child, _t, parent, _a in base if parent == index]
        if tag == SEARCH_NOT:
            return USER_FILTER_NEGATED, "{username} is inside a (!...) negation"
        if tag == SEARCH_OR and not all(holds_probe[child] for child in children):
            return (
                USER_FILTER_OR_BRANCH,
                "an (|...) branch without {username} matches whatever the login name",
            )
    return None


def _check_user_filter(template: str) -> LdapUserFilterError | None:
    """The uncached check behind user_filter_problem."""
    if len(template) > USER_FILTER_MAX_LENGTH:
        return LdapUserFilterError(
            USER_FILTER_TOO_LONG,
            f"{USER_FILTER_SETTING} is longer than {USER_FILTER_MAX_LENGTH} characters",
        )
    try:
        found = _structure_problem(template)
    except LdapUserFilterError as exc:
        return exc
    except Exception as exc:  # any failure to build the filter is a defect
        problem = LdapUserFilterError(
            USER_FILTER_INVALID_FILTER,
            f"{USER_FILTER_SETTING} is not a valid LDAP filter once {{username}} is "
            f"substituted ({type(exc).__name__})",
        )
        problem.__cause__ = exc
        return problem
    if found is None:
        return None
    reason, detail = found
    return LdapUserFilterError(reason, f"{USER_FILTER_SETTING} is refused: {detail}")


@functools.lru_cache(maxsize=16)
def user_filter_problem(template: str) -> LdapUserFilterError | None:
    """Why the template cannot be used as LDAP_USER_FILTER, or None when it can.

    Checked, in order, with fixed probe login names and never the submitted one:
    at most USER_FILTER_MAX_LENGTH characters (USER_FILTER_TOO_LONG); the
    template rules of render_user_filter; then the rendered filter must build
    into a search request exactly as `Connection.search` builds it (ldap3's
    parser and encoder, client-side, no directory call), and any exception while
    doing so (an LDAP syntax error, a RecursionError from a deeply nested
    template, a UnicodeEncodeError from a lone surrogate an environment variable
    can carry) is USER_FILTER_INVALID_FILTER with its class logged; then the
    structural rules of _structure_problem. Escaping makes the login name a
    literal inside an assertion value, so what is checked does not depend on it.

    Not refused: a {username} inside a substring, approximate, or ordering
    assertion (`(uid={username}*)`, `(uid~={username})`, `(uid>={username})`),
    which matches more entries than the named one. A name it matches to one
    entry signs in as that entry with that entry's password; a name it matches
    to more than one is refused as ambiguous (_search_user, issue #1447).
    Discouraged in ENV_VARS.

    Memoized per template string (the verdict depends on the string alone), so a
    login never re-runs the check after the first.
    """
    return _check_user_filter(template)


def _log_user_filter_problem(problem: LdapUserFilterError, when: str) -> None:
    """One ERROR naming the setting, the defect, and the class; never a login name."""
    logger.error(
        "%s; %s",
        problem,
        when,
        extra={
            "action": "ldap_user_filter_invalid",
            "setting": USER_FILTER_SETTING,
            "reason": problem.reason,
            "exception_class": type(problem.__cause__ or problem).__name__,
        },
    )


def log_ldap_startup_problems(config: Settings) -> list[str]:
    """Log the LDAP settings problems found at startup and return their actions.

    Fires only when config.auth_method == "ldap" (every LDAP setting is inert in
    the other modes). Today it checks LDAP_USER_FILTER (user_filter_problem) and
    logs one ERROR `ldap_user_filter_invalid` naming the setting and the defect,
    never the template's value. Auth still boots, the OIDC and LDAP precedent
    (an incomplete configuration never stops auth): every LDAP login then answers
    the IAM-LDAP-12 503 until the setting is fixed and auth restarted.
    `app.main.lifespan` calls this at startup.
    """
    if config.auth_method != "ldap":
        return []
    problem = user_filter_problem(config.ldap_user_filter)
    if problem is None:
        return []
    _log_user_filter_problem(problem, "every LDAP login answers 503 until it is fixed")
    return ["ldap_user_filter_invalid"]


# The login search asks the directory for at most this many entries (issue
# #1447, IAM-LDAP-16): two are enough to know a name matches more than one, and
# no login fetches an unbounded result whatever the filter matches.
_LOGIN_SEARCH_SIZE_LIMIT = 2


class _AmbiguousLoginNameError(Exception):
    """The login search matched more than one entry (issue #1447, IAM-LDAP-16).

    `at_least` is the number of matches the answer proves: the entries returned,
    and never fewer than two. Never holds a DN or the login name. Private to this
    module: _bind_user_sync turns it into the refusal (None) and its ERROR."""

    def __init__(self, at_least: int) -> None:
        super().__init__(f"the login search matched at least {at_least} entries")
        self.at_least = at_least


def _search_user(username: str) -> tuple[str, dict[str, list]] | None:
    """Bind as service account, then search for the user DN and attributes.

    Returns (user_dn, {email_attr: [values], username_attr: [values]}) when the
    search matched exactly one entry, or None only when the directory PROVED there
    is no match: a successful search with zero entries (issue #1403).

    Raises _AmbiguousLoginNameError when the answer proves more than one entry
    matches (issue #1447, IAM-LDAP-16): the search asks for at most
    _LOGIN_SEARCH_SIZE_LIMIT entries, and two entries returned (with any result
    code), or one entry with sizeLimitExceeded (the directory's own limit was
    lower, and it says more matched than it sent), is ambiguous. Nothing is bound
    as either entry, so no password is tried and no lockout counter is touched.
    Only entries count: a search result reference (a continuation into another
    server's part of the tree) is not an entry and is not followed, so a match
    behind one is not seen (Active Directory sends such references for its
    application partitions on many searches from the domain root).

    Every other outcome raises LdapUnavailableError: the service connection
    could not be opened, TLS-negotiated, or bound; the search raised; it found
    no entry and ended with any result code but success (noSuchObject on a
    misconfigured base DN, a referral, which is never followed, busy, access
    denied); or it returned one entry and ended with any result code but success
    or sizeLimitExceeded (a time limit, say): the search stopped before it
    finished, so it does not prove the entry is the only match. Like the presence
    probe, a failed search under the configured base proves nothing about the
    user. The search_filter is built by render_user_filter with the escaped
    username to prevent filter injection; a template user_filter_problem refuses
    raises LdapUnavailableError before any connection (_bind_user_sync refuses
    one first, so this is the backstop; the verdict is memoized, so asking twice
    costs nothing). This function is always synchronous (blocking ldap3 calls);
    callers use anyio.to_thread to dispatch it.
    """
    problem = user_filter_problem(settings.ldap_user_filter)
    if problem is not None:
        raise LdapUnavailableError(str(problem)) from problem
    search_filter = render_user_filter(settings.ldap_user_filter, username)
    with _service_connection() as conn:
        found = _checked_search(
            conn,
            search_base=settings.ldap_user_base_dn,
            search_filter=search_filter,
            search_scope=SUBTREE,
            attributes=[
                settings.ldap_email_attribute,
                settings.ldap_username_attribute,
            ],
            proven_absent_codes=_PRESENCE_PROVEN_ABSENT_CODES,
            description="login user search",
            size_limit=_LOGIN_SEARCH_SIZE_LIMIT,
        )
        if not found:
            return None
        entries = list(conn.entries)
        result_code = (conn.result or {}).get("result")
        if len(entries) > 1 or result_code == RESULT_SIZE_LIMIT_EXCEEDED:
            raise _AmbiguousLoginNameError(max(len(entries), 2))
        if result_code != RESULT_SUCCESS:
            raise LdapUnavailableError(
                f"login user search stopped before it finished: {conn.result}"
            )
        (entry,) = entries
        attrs = {
            settings.ldap_email_attribute: _attr_values(entry, settings.ldap_email_attribute),
            settings.ldap_username_attribute: _attr_values(entry, settings.ldap_username_attribute),
        }
        return entry.entry_dn, attrs


# Errors ldap3 raises client-side, inside bind(), about the submitted password
# itself (RFC 4013 SASLprep refusing a character, an empty password). They depend
# on the input, never on the directory, so they are a refusal: as an outage they
# would answer an existing user (the only one who reaches the user bind)
# differently from an unknown one. _bind_user_sync refuses these passwords before
# any directory call (_password_refused_by_saslprep); this is the second guard.
_USER_BIND_INPUT_REFUSALS = (LDAPSASLPrepError, LDAPPasswordIsMandatoryError)


def _bind_as_user(user_dn: str, password: str) -> bool:
    """Bind as user_dn with the submitted password.

    True when the directory accepted the bind. False for every answer the
    directory gave, whatever the result code (invalidCredentials, the codes
    directories use for a disabled, locked, or expired account, busy or
    unavailable, and a referral, which is not followed and logs one WARNING,
    IAM-LDAP-17), and for a password ldap3 refuses client-side
    (_USER_BIND_INPUT_REFUSALS). Only an existing user reaches this bind, so any
    answer here but the refusal would tell an existing account from an unknown
    one (the #1403 review). Raises LdapUnavailableError only when the bind could
    not be attempted or answered at all: the connection could not be built or
    opened, TLS failed, or no answer came within the receive timeout (the
    service connection's 30 s), which ends a silent directory here instead of
    holding the worker thread.
    """
    try:
        conn = _build_connection(user=user_dn, password=password, authentication=SIMPLE)
    except LDAPException as exc:
        raise LdapUnavailableError(f"user bind setup failed: {exc}") from exc
    try:
        try:
            bound = bool(_start_tls_and_bind(conn))
        except _USER_BIND_INPUT_REFUSALS:
            return False
        except LDAPException as exc:
            raise LdapUnavailableError(f"user bind failed: {exc}") from exc
        if not bound and (conn.result or {}).get("result") == RESULT_REFERRAL:
            # A referral is an answer like any other refusal here (IAM-LDAP-5,
            # IAM-LDAP-17): nothing follows it.
            _log_referral("user_bind")
        return bound
    finally:
        _close_connection(conn)


def _password_refused_by_saslprep(username: str, password: str) -> bool:
    """True when ldap3 would refuse this password client-side in the user bind.

    ldap3 prepares every simple-bind password with SASLprep (RFC 4013,
    validate_simple_password) inside bind() and raises for an ASCII or other
    control character (NUL and tab included), a private-use, non-character, or
    tagging code point, a display-changing character, mixed right-to-left and
    left-to-right text, or a password that maps to nothing. Asked here, before
    any directory call, the refusal is the same 401 for every username, with no
    directory traffic and one log line that names the username and the error
    class, never the password or a part of it. Asked only at the user bind, it
    would be reachable for existing users alone (the #1403 review's oracle).
    """
    try:
        validate_simple_password(password)
    except LDAPException as exc:
        logger.warning(
            "LDAP login refused before any directory call: the password is not a valid "
            "simple-bind password (SASLprep)",
            extra={
                "action": "ldap_password_refused",
                "username": username,
                "exception_class": type(exc).__name__,
            },
        )
        return True
    return False


def _bind_user_sync(username: str, password: str) -> LdapIdentity | None:
    """Authenticate a user against LDAP (issue #1403 split the two failure kinds).

    Flow: (1) bind as service account and search for the user DN; (2) bind as
    that user with the submitted password; (3) extract and return email and
    username attributes. The search filters on ldap_user_filter (injected with
    escaped username to prevent LDAP filter injection).

    Returns the LdapIdentity on success and None for every refusal: an empty
    password (refused before any call, since an LDAP simple bind with one
    succeeds anonymously), a login name that is white space alone (also before
    any call: ldap3 strips assertion values, so it could reshape the filter), a
    password SASLprep refuses (also before any call,
    _password_refused_by_saslprep), no matching entry, more than one matching
    entry (issue #1447: no bind is attempted, and one ERROR, action
    ldap_user_ambiguous, names the setting and the count, never a DN), a refused
    user bind, or an entry without the email attribute (or with no value of it
    that is text, issue #1448).

    Raises LdapUnavailableError whenever the directory could not be asked:
    incomplete configuration (logged at ERROR), an LDAP_USER_FILTER that
    user_filter_problem refuses (logged at ERROR, action
    ldap_user_filter_invalid, with no login name: issue #1446; asked before
    anything that depends on the username or password), or any connection, TLS,
    service-account bind, search, or user-bind failure (logged once at WARNING,
    action ldap_error, with the client's text in the message and the cause's
    class name in exception_class; never the password). Callers wrap this in
    anyio.to_thread to keep it off the event loop.
    """
    if not settings.ldap_server_url or not settings.ldap_user_base_dn:
        logger.error("LDAP not fully configured; login cannot be checked")
        raise LdapUnavailableError(
            "LDAP is not fully configured (ldap_server_url or ldap_user_base_dn is empty)"
        )
    filter_problem = user_filter_problem(settings.ldap_user_filter)
    if filter_problem is not None:
        _log_user_filter_problem(filter_problem, "login cannot be checked")
        raise LdapUnavailableError(str(filter_problem)) from filter_problem
    if not password:
        # LDAP anonymous bind succeeds with an empty password; reject early.
        return None
    if not username.strip():
        # ldap3 strips white space from an assertion value, so a blank login
        # name would turn `(uid=*{username})` into the presence filter
        # `(uid=*)` and sign in as the first entry (issue #1446 review). Refused
        # like an empty password: before any call, the same for every name.
        logger.warning(
            "LDAP login refused before any directory call: the login name is blank",
            extra={"action": "ldap_login_name_refused"},
        )
        return None
    if _password_refused_by_saslprep(username, password):
        return None
    try:
        try:
            try:
                found = _search_user(username)
            except _AmbiguousLoginNameError as exc:
                # Issue #1447: the filter does not name one entry for this name,
                # so no entry's password is tried. Refused like an unknown name
                # (the same 401, one search, no user bind); the operator is told
                # which setting to fix, and never which entries matched.
                logger.error(
                    "LDAP login refused: %s matches %d or more directory entries for "
                    "this login name, so no password was tried; it must match one "
                    "entry per name",
                    USER_FILTER_SETTING,
                    exc.at_least,
                    extra={
                        "action": "ldap_user_ambiguous",
                        "setting": USER_FILTER_SETTING,
                        "count": exc.at_least,
                        "username": username,
                    },
                )
                return None
            if found is None:
                logger.info(
                    "LDAP user search returned no results",
                    extra={"action": "ldap_user_not_found", "username": username},
                )
                return None
            user_dn, attrs = found
            if not _bind_as_user(user_dn, password):
                logger.warning(
                    "LDAP user bind failed (wrong password?)",
                    extra={"action": "ldap_bind_failure", "dn": user_dn},
                )
                return None
        except LDAPException as exc:
            # Backstop: every ldap3 call above already converts its own errors;
            # one that does not is still an outage, never a refusal.
            raise LdapUnavailableError(f"LDAP error during login: {exc}") from exc
    except LdapUnavailableError as exc:
        # One WARNING per outage with the client's detail (action ldap_error),
        # so operators and alerting see a down directory, not a flood of "user
        # not found" INFO lines; the caller answers without that detail.
        logger.warning(
            "LDAP unavailable during login: %s",
            exc,
            extra={
                "action": "ldap_error",
                "username": username,
                "exception_class": type(exc.__cause__ or exc).__name__,
            },
        )
        raise

    # Issue #1448: a value that is not text, or too long for its column, counts
    # as absent (IAM-LDAP-15), so no email is the refusal below and no username
    # falls back to the login name (IAM-LDAP-11), which must pass the same rule.
    # Both are read only after the user bind succeeded, so neither is reachable
    # without the user's password.
    email = _first_text_value(
        attrs.get(settings.ldap_email_attribute) or [],
        attribute=settings.ldap_email_attribute,
        dn=user_dn,
        max_length=EMAIL_MAX_LENGTH,
    )
    if not email:
        logger.warning(
            "LDAP user has no email attribute; cannot provision HERD account",
            extra={"action": "ldap_missing_email", "dn": user_dn},
        )
        return None
    # None when neither the attribute nor the login name is usable text: the
    # caller refuses only a login that would provision a new account, since a
    # returning user is found by email (issue #1448 review). Whether the account
    # exists is decided after the bind, so this is no existence oracle.
    ldap_username = _first_text_value(
        attrs.get(settings.ldap_username_attribute) or [],
        attribute=settings.ldap_username_attribute,
        dn=user_dn,
        max_length=USERNAME_MAX_LENGTH,
    ) or _text_value(username, USERNAME_MAX_LENGTH)
    return LdapIdentity(username=ldap_username, email=email, dn=user_dn)


async def bind_user(username: str, password: str) -> LdapIdentity | None:
    """Verify the user's password against LDAP and return their identity, or None.

    None is the directory's refusal of this login; LdapUnavailableError means
    the directory could not be asked (see _bind_user_sync).
    """
    return await anyio.to_thread.run_sync(_bind_user_sync, username, password)


# ---------------------------------------------------------------------------
# ADR 0011 group-sync directory client. Like the login path above (since issue
# #1403), these raise LdapUnavailableError when the directory cannot be asked;
# None (or a skip_reason) is reserved for answers the directory actually gave.
# ---------------------------------------------------------------------------

# Proven-absent result codes for base-scope DN lookups. ldap3 reports a base
# search on a nonexistent DN as a FAILED search with noSuchObject, not as an
# empty success, so proof must be told apart from errors by result code.
# invalidDNSyntax is proof too: a syntactically invalid DN provably resolves
# nothing, and cannot start resolving without the mapping being re-created,
# so classifying it as transient would misreport a permanent condition as a
# perpetual outage.
_DN_PROVEN_ABSENT_CODES = frozenset(
    {RESULT_SUCCESS, RESULT_NO_SUCH_OBJECT, RESULT_INVALID_DN_SYNTAX}
)
# For the presence probe, ONLY a plain success with zero entries is proof;
# see _user_present_by_email_sync for why noSuchObject must raise there.
_PRESENCE_PROVEN_ABSENT_CODES = frozenset({RESULT_SUCCESS})


def _checked_search(
    conn: Connection,
    *,
    search_base: str,
    search_filter: str,
    search_scope: str,
    attributes: list[str],
    proven_absent_codes: frozenset[int],
    description: str,
    size_limit: int = 0,
) -> bool:
    """Run a search whose outcome must be classified as proof or error.

    True: the search matched (conn.entries holds the results). False: the
    directory PROVED absence (no entries and the result code is in the
    caller's proven_absent_codes). Anything else raises LdapUnavailableError,
    a referral result first, whatever entries came with it (_refuse_referral,
    IAM-LDAP-17). conn.entries never holds a search result reference.
    This ladder is the module's load-bearing safety logic; every directory
    search with proof semantics must route through it so the benign-code set
    is a conscious per-call-site choice rather than a re-implementation.
    size_limit is the most entries the directory is asked for (0, the default,
    asks for no limit); a True result may then come with sizeLimitExceeded,
    which the caller reads.
    """
    try:
        ok = conn.search(
            search_base=search_base,
            search_filter=search_filter,
            search_scope=search_scope,
            attributes=attributes,
            size_limit=size_limit,
        )
    except LDAPException as exc:
        raise LdapUnavailableError(f"{description} failed: {exc}") from exc
    # A referral result is no answer, with or without entries (IAM-LDAP-17).
    _refuse_referral(conn, "search")
    if ok and conn.entries:
        return True
    result_code = (conn.result or {}).get("result")
    if result_code in proven_absent_codes:
        return False
    raise LdapUnavailableError(f"{description} failed: {conn.result}")


def _base_entry(conn: Connection, dn: str, attributes: list[str]):
    """Base-scope search for one entry by DN.

    Returns the entry, or None when the DN provably resolves nothing: a
    syntactically invalid DN (ldap3 validates client-side, before any
    request; server-side invalidDNSyntax is kept in the benign set as the
    belt for DNs that pass the client parser), an empty success, or
    noSuchObject. Raises LdapUnavailableError on any other outcome: an
    errored search proves nothing. The presence probe deliberately does NOT
    get this treatment; its base DN comes from configuration, and a
    misconfiguration there proves nothing about the user (see
    _user_present_by_email_sync).
    """
    try:
        safe_dn(dn)
    except LDAPInvalidDnError:
        return None
    if _checked_search(
        conn,
        search_base=dn,
        search_filter="(objectClass=*)",
        search_scope=BASE,
        attributes=attributes,
        proven_absent_codes=_DN_PROVEN_ABSENT_CODES,
        description=f"base search on {dn}",
    ):
        return conn.entries[0]
    return None


def _raw_values(entry, name: str) -> list:
    """Values of the attribute description `name` on an ldap3 Entry exactly as
    named (a ranged one included), [] when absent or sent with no value."""
    return list(entry[name].values) if name in entry else []


def _ranged_names(entry, attr: str) -> list[str]:
    """The attribute descriptions on entry that name attr (its type compared
    case-insensitively) with a `range=` option: `member;range=0-1499` for
    `member`, the shape a directory answers a multi-valued attribute in when it
    holds more values than one answer carries (IAM-LDAP-18)."""
    wanted = attr.lower()
    names = []
    for name in entry.entry_attributes:
        attribute_type, *options = name.split(";")
        if attribute_type.lower() == wanted and any(
            option.lower().startswith("range=") for option in options
        ):
            names.append(name)
    return names


# The text of the LdapUnavailableError an attribute answered in ranges raises
# from every read but the group member read (IAM-LDAP-18): fixed, no directory
# text.
_ATTRIBUTE_IN_RANGES_TEXT = (
    "the directory answered an attribute in ranges, which auth reads only for the "
    "group member attribute"
)


def _attr_values(entry, attr: str) -> list:
    """Values of an attribute on an ldap3 Entry, [] when absent.

    Raw: a value may be `bytes` (see _text_value). Nothing may turn one into
    account data or a log line except through _text_value.

    An attribute the directory answered in ranges (_ranged_names) raises
    LdapUnavailableError with fixed text (IAM-LDAP-18), whatever else the entry
    holds: its values are not all in this answer, and the plain name, absent
    then, would read as empty. The group member attribute is read through
    _member_values, which reads the ranges.
    """
    if _ranged_names(entry, attr):
        raise LdapUnavailableError(_ATTRIBUTE_IN_RANGES_TEXT)
    return _raw_values(entry, attr)


# The longest email and username a HERD account can hold (the users table's
# columns): a longer directory value counts as absent instead of failing at the
# database (issue #1448 review).
EMAIL_MAX_LENGTH = User.__table__.c.email.type.length
USERNAME_MAX_LENGTH = User.__table__.c.username.type.length

# Unicode categories a text value may not hold: controls (Cc: NUL, which
# Postgres cannot store, tab, newline, escape, DEL, C1), format characters (Cf:
# bidi embeddings, overrides, and isolates, zero width space, word joiner, byte
# order mark, soft hyphen; the zero width non-joiner and joiner are allowed only
# between letters or marks, see _JOINERS), line and paragraph separators (Zl,
# Zp), and surrogates (Cs).
_REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs"})


def _is_noncharacter(code_point: int) -> bool:
    """The 66 Unicode noncharacters: U+FDD0 to U+FDEF and the last two code
    points of every plane (U+FFFE, U+FFFF, U+1FFFE, ...)."""
    return 0xFDD0 <= code_point <= 0xFDEF or (code_point & 0xFFFE) == 0xFFFE


# The zero width non-joiner and joiner: format characters (Cf) that Persian and
# Indic text needs inside words, so they are allowed between two letters or
# marks (Unicode categories L* and M*) and refused anywhere else.
_JOINERS = frozenset({"\u200c", "\u200d"})


def _is_letter_or_mark(ch: str) -> bool:
    return unicodedata.category(ch)[0] in "LM"


def _refused_character(value: str, index: int) -> bool:
    """True when value[index] may not appear in a text value: a character of
    _REFUSED_CATEGORIES or a noncharacter, except a joiner (_JOINERS) between
    two letters or marks."""
    ch = value[index]
    if ch in _JOINERS:
        return not (
            0 < index < len(value) - 1
            and _is_letter_or_mark(value[index - 1])
            and _is_letter_or_mark(value[index + 1])
        )
    return unicodedata.category(ch) in _REFUSED_CATEGORIES or _is_noncharacter(ord(ch))


def _text_value(value: object, max_length: int | None = None) -> str | None:
    """A directory attribute value as text, or None when it is not text (issue
    #1448, IAM-LDAP-15). The ONE conversion of a directory value to a string:
    never `str()` one, which turns `bytes` into the text of its repr (`"b'...'"`).

    ldap3 decodes each value as UTF-8 and, with no schema loaded (this module
    asks for none, get_info=NONE), returns the raw `bytes` when that fails, so a
    value that is not UTF-8 arrives as `bytes`. Text is a `str`, or `bytes` that
    decode as strict UTF-8, that:

    - is not empty once Unicode white space is stripped (a lone space or
      no-break space is no address and no name);
    - holds no character of _REFUSED_CATEGORIES and no noncharacter, except
      a zero width non-joiner or joiner between two letters or marks
      (_refused_character);
    - is at most max_length characters, when given (the column it is bound for).

    Every other value is None, including any type but `str` and `bytes` (an int
    or a datetime, which a schema-aware ldap3 would return and this module never
    asks for). A value that passes is returned exactly as the directory gave it:
    nothing is stripped, folded, or normalized.
    """
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    if any(_refused_character(value, index) for index in range(len(value))):
        return None
    if max_length is not None and len(value) > max_length:
        return None
    return value


def _text_values(
    values: Sequence[object], max_length: int | None = None
) -> tuple[list[str], list[str]]:
    """The values that are text, in the order the directory returned them, and
    the class names of the ones that are not (for the log line; never a value)."""
    texts: list[str] = []
    refused: list[str] = []
    for value in values:
        text = _text_value(value, max_length)
        if text is None:
            refused.append(type(value).__name__)
        else:
            texts.append(text)
    return texts, refused


def _log_values_not_text(attribute: str, dn: str, refused: list[str]) -> None:
    """One WARNING per attribute read that left values out: the attribute, the
    entry (or search base) DN, the count, and the value classes, never a value."""
    logger.warning(
        "LDAP attribute %s of %s holds %d value(s) that are not text; they are ignored",
        attribute,
        dn,
        len(refused),
        extra={
            "action": "ldap_attribute_not_text",
            "attribute": attribute,
            "dn": dn,
            "count": len(refused),
            "value_classes": sorted(set(refused)),
        },
    )


def _first_text_value(
    values: Sequence[object], *, attribute: str, dn: str, max_length: int | None = None
) -> str | None:
    """The first value of a single-valued use (an email, a username, a display
    name) that is text, or None when none is: a value that is not text counts
    as absent, so the caller's missing-attribute rule applies. When values are
    left out, logs one WARNING (_log_values_not_text). Of a multi-valued
    attribute whose first value is not text and whose second is, the second is
    used: the first text value in the directory's order. max_length bounds the
    value for the column it is bound for; a longer one is left out the same way."""
    texts, refused = _text_values(values, max_length)
    if refused:
        _log_values_not_text(attribute, dn, refused)
    return texts[0] if texts else None


def _is_transport_failure(exc: LdapUnavailableError) -> bool:
    """True when exc's cause chain traces back to an ldap3 transport-class
    error (LDAPCommunicationError: socket open/receive/send/close, or a
    server-terminated session), as opposed to a non-benign directory result
    code (raised with no __cause__ at all) or a non-transport LDAPException
    (e.g. a malformed filter). Only this narrow class is worth a
    reconnect-and-retry (issue #513 item 4): anything else would just fail
    identically again on a fresh connection.
    """
    return isinstance(exc.__cause__, LDAPCommunicationError)


def _call_with_connection(op, holder: "RunConnection | None"):
    """Run op(conn): using holder's shared connection when holder is given,
    or a private, call-scoped connection otherwise (issue #513 item 2: the
    holder is always an EXPLICIT argument, never read from a module
    global, so an unrelated concurrent caller that never received it can
    never share or disturb it).

    Retry scope (item 4): a retry is attempted ONLY when ALL of the
    following hold: a holder was given, its connection was ALREADY live
    before this call (so this op is reusing an established session rather
    than performing the initial open/bind), and the failure is a
    transport-class LdapUnavailableError (_is_transport_failure). Every
    other case, no holder, an initial open/bind failure, or a non-benign
    directory result code on a live connection, raises immediately with no
    retry, exactly matching the non-shared path's single-attempt behavior:
    a connection failure must never produce a novel failure mode, only a
    possibly-recovered one.
    """
    if holder is None:
        with _service_connection(require_service_account=True) as conn:
            return op(conn)
    had_live_connection = holder.has_connection
    try:
        return op(holder.get())
    except LdapUnavailableError as exc:
        if not had_live_connection or not _is_transport_failure(exc):
            raise
        return op(holder.reconnect())


def _fetch_group_sync(
    group_dn: str, holder: "RunConnection | None" = None
) -> LdapGroupEntry | None:
    name_attr = settings.ldap_group_name_attribute
    member_attr = settings.ldap_group_member_attribute

    def _read(conn: Connection):
        # The member list is read whole on this one connection, every range
        # of it (IAM-LDAP-18), or the read raises; a transport failure on a
        # run's shared connection restarts it from the group's own search.
        entry = _base_entry(conn, group_dn, [name_attr, member_attr])
        if entry is None:
            return None
        return entry, _member_values(conn, group_dn, entry, member_attr)

    read = _call_with_connection(_read, holder)
    if read is None:
        return None
    entry, member_values = read
    name = _first_text_value(_attr_values(entry, name_attr), attribute=name_attr, dn=group_dn)
    if name is None:
        # A group without its display-name attribute (or with no text value
        # in it) is still usable; the DN stands in so the cached
        # directory_name is never empty.
        logger.warning(
            "LDAP group has no text %s value; falling back to its DN",
            name_attr,
            extra={"action": "ldap_group_missing_name", "dn": group_dn},
        )
    # An entry lacking the member attribute yields an empty tuple: AD models
    # an empty group that way, so it cannot be refused outright. Note this
    # also means fetch_group proves existence, not group-ness; mapping
    # validation warns on an empty member_dns. A member value that is not text
    # names no entry HERD can look up, so it is left out of member_dns, logged,
    # and counted: the reconciler records it as a not_text skip that suppresses
    # the group's removals, since the directory did not prove that member gone.
    # (Before issue #1448 the text of its bytes repr went on as a DN, which
    # resolved as not_found, a skip that never suppressed removals.)
    member_dns, refused = _text_values(member_values)
    if refused:
        _log_values_not_text(member_attr, group_dn, refused)
    return LdapGroupEntry(
        dn=entry.entry_dn,
        name=name if name is not None else group_dn,
        member_dns=tuple(member_dns),
        unreadable_members=len(refused),
    )


def _resolution_for(conn: Connection, member_dn: str) -> LdapMemberResolution:
    """Resolve one member DN on an already-bound connection."""
    entry = _base_entry(
        conn, member_dn, [settings.ldap_email_attribute, settings.ldap_username_attribute]
    )
    if entry is None:
        return LdapMemberResolution(None, MEMBER_SKIP_NOT_FOUND)
    # A value that is not text counts as absent (issue #1448, IAM-LDAP-15), so
    # it is the missing_email or missing_username skip, which suppresses the
    # group's removals this pass (IAM-SYNC-5).
    email = _first_text_value(
        _attr_values(entry, settings.ldap_email_attribute),
        attribute=settings.ldap_email_attribute,
        dn=entry.entry_dn,
        max_length=EMAIL_MAX_LENGTH,
    )
    username = _first_text_value(
        _attr_values(entry, settings.ldap_username_attribute),
        attribute=settings.ldap_username_attribute,
        dn=entry.entry_dn,
        max_length=USERNAME_MAX_LENGTH,
    )
    if email is None:
        return LdapMemberResolution(None, MEMBER_SKIP_MISSING_EMAIL)
    if username is None:
        return LdapMemberResolution(None, MEMBER_SKIP_MISSING_USERNAME)
    return LdapMemberResolution(LdapIdentity(username=username, email=email, dn=entry.entry_dn))


def _resolve_member_sync(member_dn: str) -> LdapMemberResolution:
    with _service_connection(require_service_account=True) as conn:
        return _resolution_for(conn, member_dn)


def _resolve_members_sync(
    member_dns: tuple[str, ...], holder: "RunConnection | None" = None
) -> list[LdapMemberResolution]:
    return _call_with_connection(
        lambda conn: [_resolution_for(conn, dn) for dn in member_dns], holder
    )


def _user_present_by_email_sync(email: str, holder: "RunConnection | None" = None) -> bool:
    """SUBTREE-search ldap_user_base_dn for the email; True iff an entry matched.

    Asymmetric with _base_entry on purpose: here even noSuchObject raises,
    because a missing or misconfigured user_base_dn proves nothing about the
    user being searched for, and the deactivation sweep may only act on
    proven absence.
    """

    def _do(conn: Connection) -> bool:
        safe_email = escape_filter_chars(email)
        return _checked_search(
            conn,
            search_base=settings.ldap_user_base_dn,
            search_filter=f"({settings.ldap_email_attribute}={safe_email})",
            search_scope=SUBTREE,
            attributes=[settings.ldap_email_attribute],
            proven_absent_codes=_PRESENCE_PROVEN_ABSENT_CODES,
            description=f"presence search for {email}",
        )

    return _call_with_connection(_do, holder)


async def fetch_group(
    group_dn: str, *, run_holder: "RunConnection | None" = None
) -> LdapGroupEntry | None:
    """Fetch a mapped group's entry: None means the DN provably does not resolve.

    That None is the ADR 0011 dangling case (mapping validation 422s on it;
    the reconciler skips the group fail-closed). Directory errors raise
    LdapUnavailableError instead.

    run_holder: pass the holder from `async with run_connection() as holder:`
    to reuse its shared connection (issue #513 items 2/3); omitted
    (default None), opens a private, call-scoped connection exactly as
    before item 3 existed.
    """
    return await anyio.to_thread.run_sync(_fetch_group_sync, group_dn, run_holder)


async def resolve_member(member_dn: str) -> LdapMemberResolution:
    """Resolve one group-member DN to the (email, username) JIT provisioning trusts.

    For a single DN (the phase 2 mapping-validation path). Reconcile passes
    over a whole membership should use resolve_members, which shares one
    connection. Resolution is a base search on the DN itself, anywhere in
    the tree; the login path and the presence probe are scoped to
    ldap_user_base_dn, so a member outside that base resolves here but
    cannot log in and is invisible to user_present_by_email (the ADR's
    group-presence credit is what keeps such users from being swept). Never
    shares a run_connection() holder: this is the single-DN validation path,
    outside any reconciler run.
    """
    return await anyio.to_thread.run_sync(_resolve_member_sync, member_dn)


async def resolve_members(
    member_dns: Sequence[str], *, run_holder: "RunConnection | None" = None
) -> list[LdapMemberResolution]:
    """Resolve a group's member DNs over ONE shared service connection.

    One connect+TLS+bind cycle per batch instead of per member (and, when
    the caller passes run_holder from an active run_connection(), the SAME
    connection fetch_group and every other mapping's resolve_members in
    that run already used: issue #513 items 2/3). A raise mid-batch
    discards the partial result, which is exactly ADR 0011's
    any-error-skips-the-group rule: the reconciler must not apply a
    half-resolved desired set.
    """
    return await anyio.to_thread.run_sync(_resolve_members_sync, tuple(member_dns), run_holder)


async def user_present_by_email(email: str, *, run_holder: "RunConnection | None" = None) -> bool:
    """Email-keyed presence probe; errors raise (never absence).

    Resolved 2026-08-12: the deactivation sweep answers presence via ONE
    paged enumeration under ldap_user_base_dn (present_emails, below), not
    per-user calls to this probe. This function's remaining sweep role is
    the disabled-account check, which needs a variant that conjoins
    ldap_disabled_filter into the search filter; disabled_emails is that
    variant, built as a paged enumeration alongside it, since this filter is
    presence-only.
    """
    return await anyio.to_thread.run_sync(_user_present_by_email_sync, email, run_holder)


# ---------------------------------------------------------------------------
# ADR 0011 phase 4: paged presence enumeration. present_emails/disabled_emails
# replace a per-user presence probe for the deactivation sweep's main pass: a
# single paged SUBTREE search under ldap_user_base_dn scales with directory
# size instead of user count, and (the load-bearing rule) a failed or
# truncated page raises LdapUnavailableError rather than returning whatever
# was collected so far. A partial enumeration must never be read as a
# complete one: the sweep would otherwise deactivate everyone the outage
# happened to cut off before.
# ---------------------------------------------------------------------------

_PAGED_SEARCH_SIZE = 500
_PAGED_COOKIE_OID = "1.2.840.113556.1.4.319"
# The most pages one walk asks for (issue #2020): 2,000 pages of
# _PAGED_SEARCH_SIZE entries is 1,000,000 matching entries (fewer when the
# directory caps its pages below the size asked for), and at 20 to 100 ms a
# page a walk of that length takes 40 to 200 seconds. A directory that keeps
# answering a paging cookie is stopped after this many searches per walk: the
# walk raises LdapUnavailableError, so the sweep changes no account
# (IAM-SWEEP-5), instead of holding the run lock forever. A transport failure
# on a run's shared connection restarts the walk once (_call_with_connection,
# IAM-SYNC-17), so one enumeration sends at most twice this many searches. A
# repeated cookie is NOT a stop: 389 Directory Server answers every page of one
# search but the last with the same cookie (its paged-results slot number), so
# only the page count ends a walk the directory never ends.
_PAGED_SEARCH_MAX_PAGES = 2000


def _paged_user_emails_sync(
    search_filter: str, description: str, holder: "RunConnection | None" = None
) -> PresentEmails:
    """Paged SUBTREE enumeration under ldap_user_base_dn, collecting every
    value of ldap_email_attribute (lowercased) across every matching entry
    (an entry may be multi-valued; every value is included) that is text: a
    value that is not (_text_value) is left out, with one WARNING for the
    whole enumeration. An entry with ANY email value left out is counted in
    the result's unreadable_entries, and its username values (read with the
    email attribute, by the same text rule) go into held_usernames, or, when it
    has none that is text, it counts in unidentified_entries (issue #1448,
    IAM-SWEEP-10).

    Loops the paged-results cookie, held on ONE connection for the whole
    enumeration, until the directory reports it exhausted, for at most
    _PAGED_SEARCH_MAX_PAGES searches per walk: a directory still sending a
    cookie after the last of them makes the walk raise LdapUnavailableError
    (issue #2020), with one ERROR log of fixed text, the bound, and the count
    of entries walked. A missing paging
    control is treated as end-of-pages ONLY once this page's result has
    already been proven success below; any other outcome (a failed search,
    a non-success result code, an LDAP exception mid-page) raises
    LdapUnavailableError instead of returning a partial set.

    holder (issue #513 item 7): when given and its connection drops
    mid-enumeration, _call_with_connection's retry-once restarts this WHOLE
    function body (including the paging cookie, reset to empty) on a fresh
    connection rather than resuming mid-page, since a paged-results cookie
    is tied to the specific session that issued it and cannot be replayed
    on a different connection.
    """
    email_attr = settings.ldap_email_attribute
    username_attr = settings.ldap_username_attribute
    attributes = list(dict.fromkeys([email_attr, username_attr]))

    def _do(conn: Connection) -> PresentEmails:
        emails: set[str] = set()
        refused: list[str] = []
        unreadable_entries = 0
        unidentified_entries = 0
        held_usernames: set[str] = set()
        entries_seen = 0
        cookie: bytes = b""
        # Read when the walk starts, like herd_common's list_walk_pages.
        for _ in range(_PAGED_SEARCH_MAX_PAGES):
            try:
                # ldap3's boolean return is NOT a success signal: for a
                # SUBTREE search it is True only when entries were found, so
                # a legitimately successful page with zero matches (the last
                # page, or a filter matching nothing) returns False. Proof
                # of success is the result CODE (checked below), the same
                # idiom _checked_search uses; the return value is ignored.
                conn.search(
                    search_base=settings.ldap_user_base_dn,
                    search_filter=search_filter,
                    search_scope=SUBTREE,
                    attributes=attributes,
                    paged_size=_PAGED_SEARCH_SIZE,
                    paged_cookie=cookie or None,
                )
            except LDAPException as exc:
                raise LdapUnavailableError(f"{description} failed: {exc}") from exc
            _refuse_referral(conn, "paged_search")
            result_code = (conn.result or {}).get("result")
            if result_code != RESULT_SUCCESS:
                raise LdapUnavailableError(f"{description} failed: {conn.result}")
            for entry in conn.entries:
                entries_seen += 1
                texts, entry_refused = _text_values(_attr_values(entry, email_attr))
                emails.update(text.lower() for text in texts)
                refused.extend(entry_refused)
                if entry_refused:
                    # Any value left out, even beside a readable one: the
                    # unreadable one may be the address an account holds.
                    unreadable_entries += 1
                    usernames, _ = _text_values(
                        _attr_values(entry, username_attr), USERNAME_MAX_LENGTH
                    )
                    if usernames:
                        held_usernames.update(name.casefold() for name in usernames)
                    else:
                        unidentified_entries += 1
            controls = (conn.result or {}).get("controls") or {}
            page_control = controls.get(_PAGED_COOKIE_OID)
            if not page_control:
                # No paging control on an already-proven-successful page:
                # the directory has nothing further to page through.
                break
            cookie = (page_control.get("value") or {}).get("cookie") or b""
            if not cookie:
                break
        else:
            # The bound reached with the directory still sending a cookie: what
            # was collected is not the whole listing, so nothing of it is used.
            logger.error(
                "LDAP paged enumeration reached its page bound before the directory ended it",
                extra={
                    "action": "ldap_enumeration_page_bound",
                    "enumeration": description,
                    "max_pages": _PAGED_SEARCH_MAX_PAGES,
                    # A count only, for the operator to set against the
                    # directory's size: a large directory walks about
                    # _PAGED_SEARCH_SIZE entries a page.
                    "entries_seen": entries_seen,
                },
            )
            raise LdapUnavailableError(
                f"{description} did not end within {_PAGED_SEARCH_MAX_PAGES} pages"
            )
        if refused:
            # One line per enumeration, not per entry (issue #1448).
            _log_values_not_text(email_attr, settings.ldap_user_base_dn, refused)
        return PresentEmails(
            emails,
            unreadable_entries,
            unidentified_entries=unidentified_entries,
            held_usernames=held_usernames,
        )

    return _call_with_connection(_do, holder)


# ---------------------------------------------------------------------------
# Issue #2030, IAM-LDAP-18: a group's member list is read whole or the group is
# unread. Active Directory answers a multi-valued attribute that holds more
# values than its MaxValRange in ranges: the values of the group's own search
# arrive under `member;range=0-1499` (an empty plain `member` beside it, if a
# server sends one, carries no value and is ignored), and each base search for
# `member;range=<next>-*` returns the next range, until one answer's range ends
# in `*`. auth walks the ranges itself (ldap3's own walk is off, see
# _build_connection), sends every search through _checked_search, and takes the
# list only from a walk that reached the final range; any other outcome raises
# LdapUnavailableError, so the group is skipped as unread (IAM-SYNC-2).
# ---------------------------------------------------------------------------

# The most searches one group read sends, the group's own base search (which
# carries the first range) included. Active Directory answers 1,500 values a
# range by default (MaxValRange; 1,000 before Windows Server 2003), so 1,000
# searches read a group of up to 1,500,000 members, more than the 1,000,000
# entries the presence enumeration admits (_PAGED_SEARCH_MAX_PAGES). A directory
# with a smaller range size admits 1,000 times it: 1,000,000 members at 1,000 a
# range, 100,000 at 100. At 20 to 100 ms a search a read of that length takes 20
# to 100 seconds. A directory that keeps answering a range that does not end in
# `*` is stopped after this many searches: the read raises LdapUnavailableError,
# which is not retried. A transport failure on a run's shared connection
# restarts the read once from the group's own search (_call_with_connection,
# IAM-SYNC-17), so one group fetch sends at most twice this many searches.
_MEMBER_RANGE_MAX_SEARCHES = 1000

# The description every range search after the first passes to _checked_search,
# so a transport error's text names no group.
_MEMBER_RANGE_SEARCH = "group member range search"

# Why a member read stopped, the `reason` of its WARNING, and the fixed text of
# the LdapUnavailableError it raises (IAM-LDAP-18). No directory text: a result
# code is a number.
MEMBER_RANGE_RESULT = "result_code"
MEMBER_RANGE_NO_ENTRY = "no_entry"
MEMBER_RANGE_NO_RANGE = "no_range"
MEMBER_RANGE_AMBIGUOUS = "ambiguous_range"
MEMBER_RANGE_MALFORMED = "malformed_range"
MEMBER_RANGE_WRONG_START = "wrong_start"
_MEMBER_RANGE_TEXTS = {
    MEMBER_RANGE_NO_ENTRY: "a range search returned no entry",
    MEMBER_RANGE_NO_RANGE: "an answer holds no range of the member attribute",
    MEMBER_RANGE_AMBIGUOUS: (
        "an answer holds the member attribute in more than one range, or both with values and "
        "in ranges"
    ),
    MEMBER_RANGE_MALFORMED: "an answer's range is not of the form <first>-<last> or <first>-*",
    MEMBER_RANGE_WRONG_START: "an answer's range does not start where the last one ended",
}


def _member_range_unread(
    reason: str, searches: int, *, result_code: int | None = None
) -> LdapUnavailableError:
    """Log one WARNING of fixed text for a member read that stopped, and return
    the LdapUnavailableError to raise: no directory text, no DN, no __cause__,
    so a run's shared connection does not retry it (_is_transport_failure)."""
    logger.warning(
        "LDAP group member list was not read whole; the group is skipped as unread",
        extra={
            "action": "ldap_group_member_range_unread",
            "reason": reason,
            "searches": searches,
        },
    )
    if reason == MEMBER_RANGE_RESULT:
        detail = f"a range search ended with result code {result_code}"
    else:
        detail = _MEMBER_RANGE_TEXTS[reason]
    return LdapUnavailableError(f"group member read stopped: {detail}")


def _parse_range(name: str) -> tuple[int, int | None] | None:
    """(first, last) of the `range=` option of an attribute description, last
    None for `*`; None when the option is not `<digits>-<digits>` with last at
    least first, or `<digits>-*`."""
    for option in name.split(";")[1:]:
        if not option.lower().startswith("range="):
            continue
        first, dash, last = option[len("range=") :].partition("-")
        if not dash or not first.isascii() or not first.isdigit():
            return None
        if last == "*":
            return int(first), None
        if not last.isascii() or not last.isdigit() or int(last) < int(first):
            return None
        return int(first), int(last)
    return None


def _member_range_search(conn: Connection, group_dn: str, attr: str, first: int):
    """One base search on the group for `<attr>;range=<first>-*`, through
    _checked_search. Returns (the entry answered, or None when none was, and
    the search's result code); the caller classifies both. The error
    _checked_search raised for an ldap3 exception (a transport failure is
    retried on a run's shared connection, IAM-SYNC-17) or for a referral answer
    (IAM-LDAP-17) is raised as it came."""
    try:
        found = _checked_search(
            conn,
            search_base=group_dn,
            search_filter="(objectClass=*)",
            search_scope=BASE,
            attributes=[f"{attr};range={first}-*"],
            proven_absent_codes=frozenset({RESULT_SUCCESS}),
            description=_MEMBER_RANGE_SEARCH,
        )
    except LdapUnavailableError as exc:
        result_code = (conn.result or {}).get("result")
        if exc.__cause__ is not None or result_code == RESULT_REFERRAL:
            raise
        # No entry, and a result code other than success.
        return None, result_code
    return (conn.entries[0] if found else None), (conn.result or {}).get("result")


def _member_values(conn: Connection, group_dn: str, entry, attr: str) -> list:
    """Every value of the group's member attribute, read whole (IAM-LDAP-18).

    An answer without the attribute in ranges is read as it came (_raw_values:
    no attribute is no members). One that carries it in ranges is walked: each
    answer, the group's own search included, must end in success and hold the
    attribute in exactly one range and not also as a plain attribute with a
    value (a plain one with no value beside the range is ignored), a range of
    the form `<first>-<last>` or `<first>-*` that starts where the last one
    ended (0 for the first); each next range is asked for with a base search on group_dn for
    `<attr>;range=<last + 1>-*` (_member_range_search), and the walk ends with
    the answer whose range ends in `*`. Any other answer raises
    LdapUnavailableError with fixed text and logs one WARNING
    (_member_range_unread), and so does reaching _MEMBER_RANGE_MAX_SEARCHES
    searches without that answer, with one ERROR instead: nothing gathered is
    returned. The values are raw (_text_values reads them).
    """
    if not _ranged_names(entry, attr):
        return _raw_values(entry, attr)
    values: list = []
    answer, result_code = entry, (conn.result or {}).get("result")
    next_first = 0
    for searches in range(1, _MEMBER_RANGE_MAX_SEARCHES + 1):
        if searches > 1:
            answer, result_code = _member_range_search(conn, group_dn, attr, next_first)
        if result_code != RESULT_SUCCESS:
            raise _member_range_unread(MEMBER_RANGE_RESULT, searches, result_code=result_code)
        if answer is None:
            raise _member_range_unread(MEMBER_RANGE_NO_ENTRY, searches)
        ranged = _ranged_names(answer, attr)
        if not ranged:
            raise _member_range_unread(MEMBER_RANGE_NO_RANGE, searches)
        # A plain attribute beside the range is refused only when it carries
        # a value: an empty one adds nothing to the list and is ignored.
        if len(ranged) > 1 or _raw_values(answer, attr):
            raise _member_range_unread(MEMBER_RANGE_AMBIGUOUS, searches)
        bounds = _parse_range(ranged[0])
        if bounds is None:
            raise _member_range_unread(MEMBER_RANGE_MALFORMED, searches)
        first, last = bounds
        if first != next_first:
            raise _member_range_unread(MEMBER_RANGE_WRONG_START, searches)
        values.extend(_raw_values(answer, ranged[0]))
        if last is None:
            return values
        next_first = last + 1
    # The bound reached with the directory still answering ranges that do not
    # end: what was gathered is not the whole list, so none of it is used.
    logger.error(
        "LDAP group member list reached its range search bound before the directory ended it",
        extra={
            "action": "ldap_group_member_range_bound",
            "max_searches": _MEMBER_RANGE_MAX_SEARCHES,
            # A count only, for the operator to set against the group's size.
            "values_read": len(values),
        },
    )
    raise LdapUnavailableError(
        f"group member read did not end within {_MEMBER_RANGE_MAX_SEARCHES} range searches"
    )


def _present_emails_sync(holder: "RunConnection | None" = None) -> PresentEmails:
    return _paged_user_emails_sync(
        f"({settings.ldap_email_attribute}=*)", "present-emails enumeration", holder
    )


def _disabled_emails_sync(holder: "RunConnection | None" = None) -> PresentEmails:
    return _paged_user_emails_sync(
        f"(&({settings.ldap_email_attribute}=*){settings.ldap_disabled_filter})",
        "disabled-emails enumeration",
        holder,
    )


async def present_emails(*, run_holder: "RunConnection | None" = None) -> PresentEmails:
    """Every email attribute value that is text seen under ldap_user_base_dn,
    lowercased, with the count of entries whose email could not be read
    (PresentEmails.unreadable_entries).

    The deactivation sweep's absence proof: a candidate whose email is not
    in this set (and was not group-presence-credited this run) is proven
    absent. Raises LdapUnavailableError on any failure or truncated page;
    never returns a partial enumeration. run_holder shares the run's
    connection (issue #513 item 7) exactly like fetch_group/resolve_members.
    """
    return await anyio.to_thread.run_sync(_present_emails_sync, run_holder)


async def disabled_emails(*, run_holder: "RunConnection | None" = None) -> PresentEmails:
    """Every email attribute value under ldap_user_base_dn matching the
    ldap_disabled_filter setting, conjoined with the email-presence filter.

    Only meaningful (and only ever called) when ldap_disabled_filter is
    nonempty; raises ValueError otherwise (a caller bug, not a directory
    outage). The setting is trusted admin configuration and is NOT escaped:
    it is a filter expression, not a value. It is rejected early with
    ValueError when it does not start with "(", to catch an obvious
    misconfiguration (e.g. a bare attribute name) before it reaches the
    directory as a malformed filter.
    """
    disabled_filter = settings.ldap_disabled_filter
    if not disabled_filter:
        raise ValueError("disabled_emails() called with ldap_disabled_filter unset")
    if not disabled_filter.startswith("("):
        raise ValueError(
            "ldap_disabled_filter must be a complete filter expression starting with '('"
        )
    return await anyio.to_thread.run_sync(_disabled_emails_sync, run_holder)
