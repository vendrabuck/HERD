"""The startup superadmin seed holds SUPERADMIN_EMAIL to registration's email rule
(issue #1400, owner decision 2026-11-29; IAM-BOOT-7).

The invariant: the seed never creates an account whose email `POST /register` would
have refused, but for one narrow fallback (owner option C, 2026-11-29: an ASCII
address on a reserved or dotless domain such as `corp.local`, tested over its space
in tests/test_seed_superadmin_email_fallback.py), and the account it creates holds
the address registration would store. The seed judges the value through
RegisterRequest's own email field (`registration_email_verdict`, inside
`superadmin_seed_email_verdict`), so `EmailStr` normalizes it first (a punycode
domain decoded to Unicode, a fullwidth domain letter or full stop mapped to ASCII,
the domain lower-cased, the part before the `@` NFC-normalized and a role mailbox
name such as `Postmaster` lower-cased) and then the one ASCII predicate,
`auth_service.email_is_ascii`, judges the normalized form.

A refused value creates nothing, logs one fixed ERROR naming the setting and a
fixed reason code (never the value), and startup continues. The rule judges only
what the seed would create: an existing superadmin, or an account already holding
the value, is never judged.

The address tables are registration's own (tests/test_register_email_ascii.py),
imported rather than copied, so the two paths are tested over one space.
Non-ASCII characters are written as escapes.
"""

from __future__ import annotations

import json
import logging
from unittest.mock import patch

import pytest
from app.config import settings
from app.database import Base
from app.models.user import Role, User
from app.schemas import auth as auth_schemas
from app.schemas.auth import (
    EMAIL_NOT_ASCII_MESSAGE,
    REGISTRATION_EMAIL_REFUSAL_CODES,
    RegisterRequest,
    registration_email_verdict,
    superadmin_seed_email_verdict,
)
from app.services import auth_service
from app.services.auth_service import create_user
from herd_common.logging import JSONFormatter
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._harness import TestSessionLocal
from tests.test_register_email_ascii import (
    ASCII_ACCEPTED,
    FOLDED_TO_ASCII,
    REFUSED_BY_EMAILSTR,
    REFUSED_BY_THE_RULE,
)

JSON = {"content-type": "application/json"}
PASSWORD = "zqzqzqzq"
USERNAME = "root"

# Values that are not an address at all, or an address EmailStr refuses for its
# domain; each is refused by registration as `value is not a valid email address`.
NOT_AN_EMAIL = {
    "no-at-sign": "superuser",
    "placeholder-from-env-example": "<super user email>",
    "words": "not an email",
    "two-at-signs": "a@b@corp.example",
    "no-local-part": "@corp.example",
    "no-domain": "admin@",
    "trailing-dot": "admin@corp.example.",
    "ip-literal": "admin@[192.0.2.1]",
    "quoted-local-part": '"admin"@corp.example',
    "embedded-newline": "admin@corp.example\nx",
    "lone-surrogate": "ad\udcffmin@corp.example",
    "over-2048-characters": "a" * 2049 + "@corp.example",
}

# Values registration refuses for a reserved or dotless domain alone, which the
# seed's fallback takes (owner option C, 2026-11-29), with the address it stores.
# tests/test_seed_superadmin_email_fallback.py tests the fallback over its space.
RESERVED_OR_DOTLESS = {
    "dotless-domain": ("admin@localhost", "admin@localhost"),
    "reserved-local-domain": ("admin@herd.local", "admin@herd.local"),
    "reserved-test-domain": ("admin@lab.test", "admin@lab.test"),
}

# What each accepted value is stored as: registration's tables, plus the forms the
# seed sees in practice (surrounding white space is trimmed by the seed itself).
ACCEPTED = {
    **FOLDED_TO_ASCII,
    **ASCII_ACCEPTED,
    "display-name-form": ("Root <root@corp.example>", "root@corp.example"),
    "upper-case-domain-only": ("root@CORP.EXAMPLE", "root@corp.example"),
    "role-mailbox-name": ("Postmaster@corp.example", "postmaster@corp.example"),
}

REFUSED = {
    **{kind: (raw, "not_ascii") for kind, (raw, _) in REFUSED_BY_THE_RULE.items()},
    **{kind: (raw, "not_an_email") for kind, raw in REFUSED_BY_EMAILSTR.items()},
    **{kind: (raw, "not_an_email") for kind, raw in NOT_AN_EMAIL.items()},
}

RULE_TEXT = {
    "not_an_email": "Email must be a valid email address",
    "not_ascii": "Email must contain only ASCII characters",
    "other": "Email must be one registration accepts",
}


@pytest.fixture
async def client(make_client):
    async with make_client() as ac:
        yield ac


async def _seed(
    email: str, password: str = PASSWORD, session_factory=TestSessionLocal, username=USERNAME
) -> None:
    from app.main import _seed_superadmin

    with (
        patch("app.main.settings") as seed_settings,
        patch("app.main.AsyncSessionLocal", session_factory),
    ):
        seed_settings.superadmin_email = email
        seed_settings.superadmin_username = username
        seed_settings.superadmin_password = password
        await _seed_superadmin()


async def _rows(session_factory=TestSessionLocal) -> list[tuple[str, Role]]:
    async with session_factory() as db:
        result = await db.execute(select(User.email, User.role).order_by(User.email))
        return [tuple(row) for row in result]


def _seed_records(caplog, level: int = logging.WARNING) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "app.main" and r.levelno >= level]


def _service_records(caplog) -> list[logging.LogRecord]:
    """Every record the auth service's own loggers left, at any level. The SQLite
    driver's DEBUG lines are left out: they repr the bound query parameters, the
    configured email among them, and are a test-only artifact (no production
    logger runs at DEBUG for it)."""
    return [r for r in caplog.records if r.name == "app" or r.name.startswith("app.")]


# The record field that holds the absolute path of the source file that logged. It is
# not text an operator or a log sink receives from the service, and it varies with where
# the repository is checked out (a directory named "tmpleak" holds the fragment "mple"
# of ".example").
_CHECKOUT_PATH_FIELDS = frozenset({"pathname"})


def _record_texts(record: logging.LogRecord) -> list[str]:
    """Everything a captured record could carry to an operator: its message, the
    line the service's JSON formatter renders (every `extra` included), and repr
    of the whole record (arguments, exception, every extra), which keeps non-ASCII
    characters the JSON form escapes. The record's `pathname` is left out of the
    repr: it names the checkout, not anything the service logged, so a scan must
    not depend on where the repository lives."""
    fields = {k: v for k, v in record.__dict__.items() if k not in _CHECKOUT_PATH_FIELDS}
    return [record.getMessage(), JSONFormatter("auth").format(record), repr(fields)]


def _carries_none_of(value: str, record: logging.LogRecord, stored: str | None = None) -> None:
    """Neither the value, nor its stored form when one is given, nor any of the
    value's non-ASCII or control characters appears in anything the record
    carries."""
    marks = {c for c in value if not c.isascii() or not c.isprintable()}
    for text in _record_texts(record):
        assert value not in text
        if stored is not None:
            assert stored not in text, (stored, text)
        for mark in marks:
            assert mark not in text, (mark, text)


def _no_seed_record_names_the_email(caplog, raw: str, stored: str) -> None:
    """The seed's own records (app.main) carry neither the configured value nor the
    stored form. Every other service record leaves out the configured value when it
    differs from the stored one; `create_user`'s INFO `User registered` line names
    the stored email by design, as for every account registration creates, so the
    stored form is not checked there."""
    for record in _service_records(caplog):
        if record.name == "app.main":
            _carries_none_of(raw, record, stored=stored)
        elif raw != stored:
            _carries_none_of(raw, record)


# --- the judge ---


def test_the_email_refusal_log_text_is_pinned():
    from app.main import SEED_EMAIL_REFUSED_LOG, SEED_EMAIL_STORED_NORMALIZED_LOG

    assert SEED_EMAIL_REFUSED_LOG == (
        "SUPERADMIN_EMAIL breaks a registration email rule: %s. "
        "The superadmin account was not created; set a value that registration "
        "accepts and recreate auth."
    )
    assert SEED_EMAIL_STORED_NORMALIZED_LOG == (
        "SUPERADMIN_EMAIL was stored as registration stores it, which differs from "
        "the configured value (the domain in lower case and IDNA-mapped, the part "
        "before the @ NFC-normalized and a role name such as Postmaster in lower "
        "case, a display name dropped). Sign in with that form, and set "
        "SUPERADMIN_EMAIL to it for the tools that read the setting."
    )


def test_every_email_refusal_code_has_its_text():
    """One text for every code the judge can answer, no more, and the ASCII one is
    registration's own 422 message."""
    from app.main import SEED_EMAIL_RULE_TEXT

    assert REGISTRATION_EMAIL_REFUSAL_CODES == ("not_an_email", "not_ascii", "other")
    assert SEED_EMAIL_RULE_TEXT == RULE_TEXT
    assert SEED_EMAIL_RULE_TEXT["not_ascii"] == EMAIL_NOT_ASCII_MESSAGE


def _register_stores(raw: str) -> str | None:
    """The email RegisterRequest stores for `raw`, or None when it refuses it."""
    try:
        return RegisterRequest(email=raw, username="newuser", password=PASSWORD).email
    except ValidationError:
        return None


SPACE = sorted(
    {raw for raw, _ in ACCEPTED.values()}
    | {raw for raw, _ in REFUSED.values()}
    | {raw for raw, _ in RESERVED_OR_DOTLESS.values()}
)


def test_the_seed_email_judge_is_registration():
    """Over the whole space, the verdict accepts exactly what RegisterRequest
    accepts, with the very address it stores, and answers a known code otherwise;
    every code but the "other" fallback is reached."""
    seen = set()
    for raw in SPACE:
        stored, code = registration_email_verdict(raw)
        assert stored == _register_stores(raw), repr(raw)
        assert (stored is None) == (code is not None), repr(raw)
        assert code is None or code in REGISTRATION_EMAIL_REFUSAL_CODES, (repr(raw), code)
        seen.add(code)
    assert seen == {None, *REGISTRATION_EMAIL_REFUSAL_CODES} - {"other"}


def test_the_seed_judge_is_registration_but_for_the_reserved_domain_fallback():
    """Over the same space, the seed's verdict is registration's for every value
    but the reserved or dotless ones, which registration refuses as not an email
    and the seed takes in the stated stored form."""
    fallback = dict(RESERVED_OR_DOTLESS.values())
    for raw in SPACE:
        if raw in fallback:
            assert registration_email_verdict(raw) == (None, "not_an_email"), repr(raw)
            assert superadmin_seed_email_verdict(raw) == (fallback[raw], None), repr(raw)
        else:
            assert superadmin_seed_email_verdict(raw) == registration_email_verdict(raw), repr(raw)


@pytest.mark.parametrize("kind", sorted(REFUSED))
def test_the_verdict_names_the_rule_each_refused_value_breaks(kind):
    raw, code = REFUSED[kind]
    assert registration_email_verdict(raw) == (None, code)


@pytest.mark.parametrize("kind", sorted(ACCEPTED))
def test_the_verdict_answers_the_stored_form_of_each_accepted_value(kind):
    raw, stored = ACCEPTED[kind]
    assert registration_email_verdict(raw) == (stored, None)
    assert stored.isascii()


def test_the_verdict_consults_the_shared_predicate_at_call_time(monkeypatch):
    """The judge is the one predicate, not a copy: replaced by one that refuses
    everything, an ordinary ASCII address is refused as not ASCII."""

    def refuse_all(email: str) -> bool:
        return False

    monkeypatch.setattr(auth_schemas, "email_is_ascii", refuse_all)
    assert registration_email_verdict("root@corp.example") == (None, "not_ascii")


def test_a_refusal_the_judge_does_not_know_is_other(monkeypatch):
    """The fallback: a rule of the email field that is neither EmailStr's nor the
    ASCII rule answers "other", never an exception and never acceptance."""

    def new_rule(email: str) -> bool:
        raise ValueError("Some future email rule")

    monkeypatch.setattr(auth_schemas, "email_is_ascii", new_rule)
    assert registration_email_verdict("root@corp.example") == (None, "other")


# --- the seed: values that create no account ---


@pytest.mark.parametrize("value", ["", " ", "\t\n "], ids=["empty", "space", "white-space"])
async def test_an_unset_or_blank_email_skips_the_seed_silently(value, caplog):
    """IAM-BOOT-1: an empty or white-space-only value skips the seed before any
    judgement; nothing is created and the seed logs nothing at WARNING or above."""
    with caplog.at_level(logging.DEBUG):
        await _seed(value)
    assert await _rows() == []
    assert _seed_records(caplog) == []


@pytest.mark.parametrize("kind", sorted(REFUSED))
async def test_a_value_registration_refuses_creates_nothing_and_logs_one_error(kind, caplog):
    """IAM-BOOT-7: no account, exactly one ERROR naming the setting and the rule,
    with the fixed reason code in its `reason`, carrying nothing of the value; the
    seed returns, so startup continues."""
    from app.main import SEED_EMAIL_REFUSED_LOG

    raw, code = REFUSED[kind]
    with caplog.at_level(logging.DEBUG):
        await _seed(raw)

    assert await _rows() == []
    records = _seed_records(caplog)
    assert len(records) == 1
    (record,) = records
    assert record.levelno == logging.ERROR
    assert record.getMessage() == SEED_EMAIL_REFUSED_LOG % RULE_TEXT[code]
    assert record.args == (RULE_TEXT[code],)
    assert (record.action, record.setting, record.reason) == (
        "superadmin_seed_refused",
        "SUPERADMIN_EMAIL",
        code,
    )
    rendered = json.loads(JSONFormatter("auth").format(record))
    assert rendered["reason"] == code
    assert rendered["setting"] == "SUPERADMIN_EMAIL"
    for every in _service_records(caplog):
        _carries_none_of(raw, every)


@pytest.mark.parametrize(
    "value",
    ["zqxjzqxj", "zqxj@zqxj.local.", "zq\u0430xj@zqxj.example", "zqxj@xn--zqxj-sed.example"],
    ids=["not-an-email", "reserved-domain-trailing-dot", "cyrillic-letter", "punycode-domain"],
)
async def test_the_error_carries_no_run_of_the_value(value, caplog):
    """Values built from "zqxj", so no run of 4 or more of their characters appears
    in the service's own fixed log text: none appears in anything any record the
    seed leaves carries (`_record_texts`: not the source path of the checkout, which
    the repository's location decides)."""
    with caplog.at_level(logging.DEBUG):
        await _seed(value)
    fragments = {value[i : i + 4] for i in range(len(value) - 3)}
    assert len(_seed_records(caplog, logging.ERROR)) == 1
    for record in _service_records(caplog):
        for text in _record_texts(record):
            assert not [f for f in fragments if f in text], text


async def test_a_refused_email_and_a_refused_password_log_one_error_each(caplog):
    """Both values are judged before the seed returns, so the operator sees both
    rules on one boot: the email's ERROR, then the password's, and no account."""
    from app.main import SEED_EMAIL_REFUSED_LOG, SEED_VALUE_REFUSED_LOG

    with caplog.at_level(logging.DEBUG):
        await _seed("zq\u0430xj@corp.example", password="zq")
    assert await _rows() == []
    assert [r.getMessage() for r in _seed_records(caplog)] == [
        SEED_EMAIL_REFUSED_LOG % "Email must contain only ASCII characters",
        SEED_VALUE_REFUSED_LOG % "Password must be at least 8 characters",
    ]


async def test_a_refused_password_with_a_good_email_still_logs_only_the_password(caplog):
    from app.main import SEED_VALUE_REFUSED_LOG

    with caplog.at_level(logging.DEBUG):
        await _seed("root@corp.example", password="zq")
    assert await _rows() == []
    assert [r.getMessage() for r in _seed_records(caplog)] == [
        SEED_VALUE_REFUSED_LOG % "Password must be at least 8 characters",
    ]


# --- the seed: values that create the account ---


SEED_ACCEPTED = {**ACCEPTED, **RESERVED_OR_DOTLESS}


@pytest.mark.parametrize("kind", sorted(SEED_ACCEPTED))
async def test_an_accepted_value_is_seeded_in_the_form_registration_stores(kind, caplog):
    """IAM-BOOT-7: the account holds the address registration would store, never
    the configured spelling; no ERROR, and the fixed WARNING exactly when the two
    differ (login compares emails exactly, IAM-LOGIN-1)."""
    from app.main import SEED_EMAIL_STORED_NORMALIZED_LOG

    raw, stored = SEED_ACCEPTED[kind]
    with caplog.at_level(logging.DEBUG):
        await _seed(raw)

    assert await _rows() == [(stored, Role.SUPERADMIN)]
    messages = [r.getMessage() for r in _seed_records(caplog)]
    if stored == raw:
        assert messages == []
    else:
        assert messages == [SEED_EMAIL_STORED_NORMALIZED_LOG]
    _no_seed_record_names_the_email(caplog, raw, stored)


async def test_surrounding_white_space_is_trimmed_without_a_warning(caplog):
    with caplog.at_level(logging.DEBUG):
        await _seed("  root@corp.example\t")
    assert await _rows() == [("root@corp.example", Role.SUPERADMIN)]
    assert _seed_records(caplog) == []


@pytest.mark.parametrize(
    "raw, stored",
    [
        ("root@\uff43orp.example", "root@corp.example"),
        ("Root@CORP.Example", "Root@corp.example"),
    ],
    ids=["fullwidth-letter-in-domain", "upper-case-domain"],
)
async def test_the_seeded_superadmin_signs_in_with_the_stored_form(
    client, monkeypatch, raw, stored
):
    """The stored form signs in at the real login route; the configured spelling
    is an unknown email (401), as for an account registration created from it."""
    monkeypatch.setattr(settings, "auth_method", "local", raising=False)
    await _seed(raw)
    ok = await client.post("/login", json={"email": stored, "password": PASSWORD})
    assert ok.status_code == 200, ok.text
    typed = await client.post("/login", json={"email": raw, "password": PASSWORD})
    assert typed.status_code == 401, typed.text


# --- the rule never judges an existing account ---


async def test_an_existing_non_ascii_superadmin_is_untouched_and_signs_in(
    client, monkeypatch, caplog
):
    """A superadmin seeded before the rule with a non-ASCII email keeps working:
    with a superadmin present the seed judges nothing, whatever the value, logs
    nothing, and the account still signs in."""
    monkeypatch.setattr(settings, "auth_method", "local", raising=False)
    legacy = "\u0430dmin@b\u00fccher.example"
    async with TestSessionLocal() as db:
        await create_user(db, legacy, "legacy", PASSWORD, Role.SUPERADMIN)

    with caplog.at_level(logging.DEBUG):
        await _seed(legacy)
        await _seed("zq\u0430xj@corp.example")
        await _seed("not an email")
        await _seed("root@corp.example")

    assert await _rows() == [(legacy, Role.SUPERADMIN)]
    assert _seed_records(caplog) == []
    response = await client.post("/login", json={"email": legacy, "password": PASSWORD})
    assert response.status_code == 200, response.text


async def test_a_refused_value_held_by_an_account_is_the_error_and_the_account_is_untouched(
    caplog,
):
    """IAM-BOOT-7 before IAM-BOOT-2, as registration answers its 422 before the
    collision pre-check: with no superadmin and the configured value held by an
    account (an LDAP account, which has no ASCII rule), the value is still the
    seed's ERROR, the account is left exactly as it was, and no query is sent
    with the refused value."""
    held = "\u0430dmin@corp.example"
    async with TestSessionLocal() as db:
        await create_user(db, held, "ldapuser", PASSWORD, Role.USER)

    with caplog.at_level(logging.DEBUG):
        await _seed(held)

    assert await _rows() == [(held, Role.USER)]
    assert [(r.levelno, r.reason) for r in _seed_records(caplog)] == [(logging.ERROR, "not_ascii")]


@pytest.mark.parametrize(
    "value",
    ["ad\x00min@corp.example", "ad\udcffmin@corp.example", "ad\x7fmin@corp.example"],
    ids=["nul", "lone-surrogate", "delete-control"],
)
async def test_a_value_no_database_can_hold_never_reaches_a_query(value, caplog):
    """A NUL or a lone surrogate (what a non-UTF-8 byte in the environment
    becomes) would make the existence query itself raise and stop auth: the value
    is refused before any query, so the seed returns with its ERROR."""
    with caplog.at_level(logging.DEBUG):
        await _seed(value)
    assert await _rows() == []
    assert [(r.levelno, r.reason) for r in _seed_records(caplog)] == [
        (logging.ERROR, "not_an_email")
    ]


# --- the existence check finds the account in either form ---


@pytest.mark.parametrize(
    "configured",
    [
        "root@\uff43orp.example",
        "root@corp\uff0eexample",
        "root@CORP.EXAMPLE",
        "Root User <root@corp.example>",
    ],
    ids=["fullwidth-letter", "fullwidth-full-stop", "upper-case-domain", "display-name"],
)
async def test_a_value_that_normalizes_to_an_existing_email_finds_that_account(configured, caplog):
    """The configured value differs from an account's email only by registration's
    normalization: the seed finds that account (IAM-BOOT-2's WARNING), creates no
    second one, and does not fail on the unique email column."""
    async with TestSessionLocal() as db:
        await create_user(db, "root@corp.example", "someone", PASSWORD, Role.USER)

    with caplog.at_level(logging.DEBUG):
        await _seed(configured)

    assert await _rows() == [("root@corp.example", Role.USER)]
    assert [r.levelno for r in _seed_records(caplog)] == [logging.WARNING]


async def test_an_account_holding_the_value_as_configured_is_still_found(caplog):
    """An account holding the configured spelling exactly, one registration would
    not have stored (a single sign-on first login keeps an upper-case domain as
    sent), is found as it was before the rule: no second account in the stored
    form."""
    async with TestSessionLocal() as db:
        db.add(
            User(
                email="root@CORP.example",
                username="someone",
                full_name="someone",
                auth_source="oidc",
                role=Role.USER,
            )
        )
        await db.commit()

    with caplog.at_level(logging.DEBUG):
        await _seed("root@CORP.example")

    assert await _rows() == [("root@CORP.example", Role.USER)]
    assert [r.levelno for r in _seed_records(caplog)] == [logging.WARNING]


async def test_accounts_holding_both_forms_are_one_warning_not_a_crash(caplog):
    """Both forms the lookup asks for can be held at once: a single sign-on account
    keeps the upper-case domain as sent, and a registered one holds the lower-cased
    form. The existence check still answers once (it reads at most one id), so the
    seed logs IAM-BOOT-2's WARNING and returns instead of raising out of startup."""
    async with TestSessionLocal() as db:
        db.add(
            User(
                email="root@CORP.example",
                username="someone",
                full_name="someone",
                auth_source="oidc",
                role=Role.USER,
            )
        )
        await db.commit()
        await create_user(db, "root@corp.example", "another", PASSWORD, Role.USER)

    with caplog.at_level(logging.DEBUG):
        await _seed("root@CORP.example")

    assert await _rows() == [
        ("root@CORP.example", Role.USER),
        ("root@corp.example", Role.USER),
    ]
    assert [r.levelno for r in _seed_records(caplog)] == [logging.WARNING]


@pytest.mark.parametrize(
    "existing, configured",
    [
        ("Root@corp.example", "root@corp.example"),
        ("root@corp.example", "Root@corp.example"),
    ],
    ids=["existing-upper-configured-lower", "existing-lower-configured-upper"],
)
async def test_the_part_before_the_at_compares_exactly_as_registration_does(existing, configured):
    """Not made worse, not fixed here: registration's pre-check compares the stored
    email exactly (IAM-REG-3), so `Root@...` and `root@...` are two accounts there,
    and the seed's existence check compares the same way, in both directions."""
    async with TestSessionLocal() as db:
        await create_user(db, existing, "someone", PASSWORD, Role.USER)

    await _seed(configured)

    assert sorted(await _rows()) == sorted([(existing, Role.USER), (configured, Role.SUPERADMIN)])


# --- the insert loses to a unique constraint ---

CONFLICT_EMAIL = "zqxj@corp.example"
CONFLICT_USERNAME = "zqxjadmin"


class _RecordingSessions:
    """A session factory that hands out harness sessions and keeps each one, so a
    test can use the seed's own session after the seed has returned."""

    def __init__(self):
        self.sessions = []

    def __call__(self):
        session = TestSessionLocal()
        self.sessions.append(session)
        return session


async def _seed_conflict(caplog, sessions) -> None:
    with caplog.at_level(logging.DEBUG):
        await _seed(CONFLICT_EMAIL, session_factory=sessions, username=CONFLICT_USERNAME)


def _assert_one_conflict_warning(caplog, code: str) -> None:
    """Exactly one seed record: the fixed WARNING with its code, carrying neither
    configured value nor any exception or driver text."""
    from app.main import SEED_CONFLICT_LOG, SEED_CONFLICT_TEXT

    records = _seed_records(caplog)
    assert len(records) == 1
    (record,) = records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == SEED_CONFLICT_LOG % SEED_CONFLICT_TEXT[code]
    assert record.args == (SEED_CONFLICT_TEXT[code],)
    assert (record.action, record.reason) == ("superadmin_seed_conflict", code)
    assert record.exc_info is None
    for every in (r for r in caplog.records if r.name == "app.main"):
        for text in _record_texts(every):
            for value in (CONFLICT_EMAIL, CONFLICT_USERNAME, "UNIQUE", "IntegrityError"):
                assert value not in text, (value, text)


async def _session_still_answers(sessions) -> None:
    """The seed's session answers a query after the rollback: it is not left in a
    failed transaction."""
    assert sessions.sessions
    rows = (await sessions.sessions[-1].execute(select(User.id))).scalars().all()
    assert rows


def test_the_conflict_log_text_is_pinned():
    from app.main import SEED_CONFLICT_LOG, SEED_CONFLICT_TEXT

    assert SEED_CONFLICT_LOG == (
        "The superadmin account was not created: %s. If another auth instance created "
        "it at the same moment, nothing needs doing; otherwise set a value no account "
        "holds and recreate auth."
    )
    assert SEED_CONFLICT_TEXT == {
        "email_taken": "SUPERADMIN_EMAIL is already held by an account",
        "username_taken": "SUPERADMIN_USERNAME is already held by an account",
        "other": "a value it needs is already held by an account",
    }


async def test_a_username_held_under_another_email_is_one_warning_not_a_crash(caplog):
    """The seed checks the email, not the username, beforehand: a regular account
    holding SUPERADMIN_USERNAME under another email makes the insert lose to the
    unique username. The seed rolls back, logs the fixed WARNING, and returns, so
    startup continues instead of restarting into the same loss."""
    async with TestSessionLocal() as db:
        await create_user(db, "someone@corp.example", CONFLICT_USERNAME, PASSWORD, Role.USER)
    sessions = _RecordingSessions()

    await _seed_conflict(caplog, sessions)

    assert await _rows() == [("someone@corp.example", Role.USER)]
    _assert_one_conflict_warning(caplog, "username_taken")
    await _session_still_answers(sessions)


async def test_an_insert_that_loses_a_race_is_one_warning_not_a_crash(caplog, monkeypatch):
    """Two auth instances start at once: the other one inserts the superadmin
    between this one's existence check and its insert (simulated inside the
    check). The loser rolls back, logs the fixed WARNING naming the email, and
    returns; the winner's account is the only one."""
    real_email_registered = auth_service.email_registered
    calls = []

    async def check_then_lose(db, *emails):
        calls.append(emails)
        answer = await real_email_registered(db, *emails)
        if len(calls) == 1:
            async with TestSessionLocal() as other:
                await create_user(
                    other, CONFLICT_EMAIL, CONFLICT_USERNAME, PASSWORD, Role.SUPERADMIN
                )
        return answer

    monkeypatch.setattr(auth_service, "email_registered", check_then_lose)
    sessions = _RecordingSessions()

    await _seed_conflict(caplog, sessions)

    assert await _rows() == [(CONFLICT_EMAIL, Role.SUPERADMIN)]
    _assert_one_conflict_warning(caplog, "email_taken")
    assert len(calls) == 2  # the existence check, then the reading of the loss
    await _session_still_answers(sessions)


async def test_a_loss_on_no_known_value_is_the_generic_warning(caplog, monkeypatch):
    """An IntegrityError after which neither the email nor the username is held
    (no other unique column exists today) is the fallback code, still one WARNING
    and no exception."""

    async def lose(*args, **kwargs):
        raise IntegrityError("INSERT INTO users", {}, Exception("zqxj driver text"))

    monkeypatch.setattr(auth_service, "create_user", lose)
    async with TestSessionLocal() as db:
        await create_user(db, "someone@corp.example", "someone", PASSWORD, Role.USER)
    sessions = _RecordingSessions()

    await _seed_conflict(caplog, sessions)

    assert await _rows() == [("someone@corp.example", Role.USER)]
    _assert_one_conflict_warning(caplog, "other")
    for record in caplog.records:
        assert "zqxj driver text" not in record.getMessage()
    await _session_still_answers(sessions)


async def test_the_seed_rolls_back_a_lost_insert_itself(caplog, monkeypatch):
    """The seed does not rely on `create_user` rolling back: a stand-in that loses
    the insert and leaves the session in its failed transaction still gives one
    WARNING with the right code, because the seed rolls back before it reads the
    rows."""

    async def lose_without_rollback(db, *, email, username, password, role):
        db.add(User(email=email, username=username, full_name=username, role=role))
        await db.commit()

    monkeypatch.setattr(auth_service, "create_user", lose_without_rollback)
    async with TestSessionLocal() as db:
        await create_user(db, "someone@corp.example", CONFLICT_USERNAME, PASSWORD, Role.USER)
    sessions = _RecordingSessions()

    await _seed_conflict(caplog, sessions)

    assert await _rows() == [("someone@corp.example", Role.USER)]
    _assert_one_conflict_warning(caplog, "username_taken")
    await _session_still_answers(sessions)


# --- through the real startup path ---


@pytest.fixture
async def private_db():
    """A database of its own for the lifespan, which also creates and stamps the
    schema, so the shared harness database is never stamped."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine, async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _start(private_db, monkeypatch, email: str) -> None:
    from app.main import app, lifespan

    engine, session_factory = private_db
    monkeypatch.setattr(settings, "superadmin_email", email, raising=False)
    monkeypatch.setattr(settings, "superadmin_username", USERNAME, raising=False)
    monkeypatch.setattr(settings, "superadmin_password", PASSWORD, raising=False)
    monkeypatch.setattr(settings, "auth_method", "local", raising=False)
    with (
        patch("app.main.engine", engine),
        patch("app.main.AsyncSessionLocal", session_factory),
        patch("app.main.ldap_group_sync_loop_enabled", return_value=False),
    ):
        async with lifespan(app):
            pass


async def test_auth_starts_with_a_refused_email_and_creates_no_superadmin(
    private_db, monkeypatch, caplog
):
    """The real lifespan: a refused SUPERADMIN_EMAIL neither raises nor stops
    startup; it leaves no account and exactly one ERROR, the seed's."""
    from app.main import SEED_EMAIL_REFUSED_LOG

    raw = "admin@xn--crp-sed.example"
    with caplog.at_level(logging.DEBUG):
        await _start(private_db, monkeypatch, raw)

    assert await _rows(private_db[1]) == []
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.getMessage() for r in errors] == [
        SEED_EMAIL_REFUSED_LOG % "Email must contain only ASCII characters"
    ]
    for record in _service_records(caplog):
        _carries_none_of(raw, record)


async def test_auth_starts_and_seeds_a_folded_email_in_its_stored_form(
    private_db, monkeypatch, caplog
):
    with caplog.at_level(logging.DEBUG):
        await _start(private_db, monkeypatch, "root@corp\u3002example")

    assert await _rows(private_db[1]) == [("root@corp.example", Role.SUPERADMIN)]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    _no_seed_record_names_the_email(caplog, "root@corp\u3002example", "root@corp.example")
