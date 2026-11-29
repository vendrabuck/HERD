"""Issue #1400 at local registration (owner decision, 2026-11-28): no account is
created through `POST /register` with an email holding a character outside ASCII,
judged after `EmailStr` has normalized the address, by the ONE predicate a single
sign-on first login also uses (`auth_service.email_is_ascii`).

What `EmailStr` (pydantic 2 over email-validator 2) does before the rule judges, as
these tests pin it:

- The domain is IDNA (UTS 46) processed and stored in its Unicode form: a punycode
  `xn--` domain is DECODED, so `xn--bcher-kva` is judged and would be stored as
  `b`, u with diaeresis, `cher`; a fullwidth letter or a fullwidth or ideographic
  full stop in the domain is MAPPED to its ASCII form, so the address judged and
  stored is ASCII.
- The local part is NFC-normalized: a combining acute after `e` becomes the
  precomposed letter (still non-ASCII), and the Kelvin sign (U+212A), whose NFC form
  is the Latin capital K, becomes ASCII.
- Zero-width characters, no-break space, C1 controls, and bidi controls are refused
  by email-validator itself ("unsafe characters"), and a lone surrogate by the
  shared body check (OPS-VALID-6), before the ASCII rule runs.

So the rule refuses exactly the addresses whose stored form would hold a character
outside ASCII. Non-ASCII characters are written as escapes so this file stays
reviewable. Existing accounts are not affected: a stored non-ASCII email still
signs in (`test_an_existing_account_with_a_non_ascii_email_still_signs_in`).
"""

from __future__ import annotations

import pytest
from app.models.user import User
from app.schemas import auth as auth_schemas
from app.schemas.auth import EMAIL_NOT_ASCII_MESSAGE, RegisterRequest
from app.services import auth_service
from app.services.auth_service import FederatedLogin, create_user
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import func, select

from tests._harness import TestSessionLocal

JSON = {"content-type": "application/json"}
PASSWORD = "password123"
EMAIL_STR = TypeAdapter(EmailStr)


@pytest.fixture
async def client(make_client):
    async with make_client() as ac:
        yield ac


async def _emails() -> list[str]:
    async with TestSessionLocal() as db:
        return list((await db.execute(select(User.email))).scalars().all())


async def _user_count() -> int:
    async with TestSessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(User))).scalar_one()


async def _register(client, email: str, username: str = "newuser"):
    return await client.post(
        "/register", json={"email": email, "username": username, "password": PASSWORD}
    )


def test_the_message_is_pinned():
    assert EMAIL_NOT_ASCII_MESSAGE == "Email must contain only ASCII characters"


def test_registration_and_first_login_share_one_predicate(monkeypatch):
    """The schema calls the very function `_first_login_refusal` calls, not a copy,
    and each path consults it at call time: a predicate replaced by one that refuses
    everything refuses an ordinary ASCII address on both paths."""
    assert auth_schemas.email_is_ascii is auth_service.email_is_ascii
    login = FederatedLogin(
        issuer="https://idp.example.test",
        subject="sub-1",
        email="admin@corp.example",
        email_verified=True,
        username="admin",
        full_name=None,
    )
    assert auth_service._first_login_refusal(login) is None
    RegisterRequest(email="admin@corp.example", username="admin", password=PASSWORD)

    def refuse_all(email: str) -> bool:
        return False

    monkeypatch.setattr(auth_service, "email_is_ascii", refuse_all)
    monkeypatch.setattr(auth_schemas, "email_is_ascii", refuse_all)
    assert auth_service._first_login_refusal(login) == "email_invalid"
    with pytest.raises(ValidationError):
        RegisterRequest(email="admin@corp.example", username="admin", password=PASSWORD)


# Each value is a raw address that EmailStr accepts and whose normalized form still
# holds a character outside ASCII; the second item is that normalized form.
REFUSED_BY_THE_RULE = {
    "dotless-i-in-local": ("adm\u0131n@corp.example", "adm\u0131n@corp.example"),
    "dotless-i-in-domain": ("admin@corp.exam\u0131ple", "admin@corp.exam\u0131ple"),
    "fullwidth-letter-in-local": ("\uff41dmin@corp.example", "\uff41dmin@corp.example"),
    "math-bold-letter-in-local": ("\U0001d41admin@corp.example", "\U0001d41admin@corp.example"),
    "ligature-in-local": ("\ufb01le@corp.example", "\ufb01le@corp.example"),
    "cyrillic-a-in-local": ("\u0430dmin@corp.example", "\u0430dmin@corp.example"),
    "cyrillic-o-in-domain": ("admin@c\u043erp.example", "admin@c\u043erp.example"),
    "greek-iota-in-local": ("adm\u03b9n@corp.example", "adm\u03b9n@corp.example"),
    "greek-omicron-in-domain": ("admin@c\u03bfrp.example", "admin@c\u03bfrp.example"),
    "combining-acute-in-local": ("admine\u0301@corp.example", "admin\u00e9@corp.example"),
    "combining-acute-in-domain": ("admin@corpe\u0301.example", "admin@corp\u00e9.example"),
    "precomposed-latin-1-in-local": ("\u00e0dmin@corp.example", "\u00e0dmin@corp.example"),
    "cjk-local-part": ("\u7528\u6237@corp.example", "\u7528\u6237@corp.example"),
    "idn-domain-in-unicode": ("admin@b\u00fccher.example", "admin@b\u00fccher.example"),
    # The punycode forms: EmailStr decodes them, and the decoded form is judged.
    "idn-domain-in-punycode": ("admin@xn--bcher-kva.example", "admin@b\u00fccher.example"),
    "idn-domain-in-upper-case-punycode": (
        "admin@XN--BCHER-KVA.example",
        "admin@b\u00fccher.example",
    ),
    "cyrillic-lookalike-domain-in-punycode": (
        "admin@xn--crp-sed.example",
        "admin@c\u043erp.example",
    ),
}

# Raw addresses EmailStr refuses itself, before the ASCII rule: each answers its own
# `value_error` at the email field, with email-validator's reason.
REFUSED_BY_EMAILSTR = {
    "zero-width-space": "ad\u200bmin@corp.example",
    "zero-width-space-in-domain": "admin@co\u200brp.example",
    "zero-width-joiner": "ad\u200dmin@corp.example",
    "zero-width-non-joiner-in-domain": "admin@co\u200crp.example",
    "byte-order-mark": "\ufeffadmin@corp.example",
    "word-joiner": "ad\u2060min@corp.example",
    "no-break-space": "admin\u00a0x@corp.example",
    "c1-control": "ad\u0085min@corp.example",
    "right-to-left-override": "admin\u202e@corp.example",
    "left-to-right-mark": "admin\u200e@corp.example",
    "fullwidth-commercial-at": "admin\uff20corp.example",
    "invalid-punycode-label": "admin@xn--zz.example",
}

# Raw addresses holding a non-ASCII character that EmailStr maps to ASCII: the
# address judged, and stored, is the ASCII one, so registration accepts it.
FOLDED_TO_ASCII = {
    "fullwidth-letter-in-domain": ("admin@\uff43orp.example", "admin@corp.example"),
    "fullwidth-full-stop-in-domain": ("admin@corp\uff0eexample", "admin@corp.example"),
    "ideographic-full-stop-in-domain": ("admin@corp\u3002example", "admin@corp.example"),
    "kelvin-sign-in-local": ("\u212aelvin@corp.example", "Kelvin@corp.example"),
}

ASCII_ACCEPTED = {
    "plain": ("admin@corp.example", "admin@corp.example"),
    "plus-tag-and-punctuation": (
        "Alice.Smith+ops_1-x@corp.example",
        "Alice.Smith+ops_1-x@corp.example",
    ),
    "upper-case-domain": ("admin@CORP.Example", "admin@corp.example"),
    "apostrophe": ("o'brien@corp.example", "o'brien@corp.example"),
}


@pytest.mark.parametrize("kind", sorted(REFUSED_BY_THE_RULE))
def test_emailstr_normalizes_each_refused_case_to_the_form_the_rule_judges(kind):
    """The cases above are what they claim: EmailStr ACCEPTS the raw address (so the
    refusal below is the ASCII rule's, not EmailStr's) and normalizes it to a form
    that holds a character outside ASCII."""
    raw, normalized = REFUSED_BY_THE_RULE[kind]
    assert EMAIL_STR.validate_python(raw) == normalized
    assert not normalized.isascii()


@pytest.mark.parametrize("kind", sorted(REFUSED_BY_THE_RULE))
async def test_a_registration_whose_stored_email_would_not_be_ascii_is_refused(client, kind):
    """IAM-REG-2: the 422 `value_error` at `["body", "email"]` with the pinned message,
    no submitted value echoed, and no account created."""
    raw, _ = REFUSED_BY_THE_RULE[kind]
    response = await _register(client, raw)
    assert response.status_code == 422, response.text
    assert response.json() == {
        "detail": [
            {
                "type": "value_error",
                "loc": ["body", "email"],
                "msg": "Value error, " + EMAIL_NOT_ASCII_MESSAGE,
            }
        ]
    }
    assert "admin" not in response.text
    assert await _user_count() == 0


@pytest.mark.parametrize("kind", sorted(REFUSED_BY_THE_RULE))
async def test_the_refusal_is_the_same_when_the_imitated_account_exists(client, kind):
    """The rule runs in the schema, before the collision pre-check, so a look-alike of
    an existing account gets the same 422 as any other non-ASCII address, never the
    409 that would tell the caller the imitated account exists."""
    async with TestSessionLocal() as db:
        await create_user(db, "admin@corp.example", "admin", PASSWORD)
    raw, _ = REFUSED_BY_THE_RULE[kind]
    response = await _register(client, raw)
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["msg"] == "Value error, " + EMAIL_NOT_ASCII_MESSAGE
    assert await _emails() == ["admin@corp.example"]


@pytest.mark.parametrize("kind", sorted(REFUSED_BY_EMAILSTR))
async def test_invisible_and_control_characters_are_refused_by_emailstr_first(client, kind):
    response = await _register(client, REFUSED_BY_EMAILSTR[kind])
    assert response.status_code == 422, response.text
    (error,) = response.json()["detail"]
    assert (error["type"], error["loc"]) == ("value_error", ["body", "email"])
    assert error["msg"].startswith("value is not a valid email address: ")
    assert EMAIL_NOT_ASCII_MESSAGE not in error["msg"]
    assert await _user_count() == 0


@pytest.mark.parametrize("escape", ["\\ud800", "\\udfff"])
async def test_a_lone_surrogate_in_the_email_is_the_shared_body_check(client, escape):
    body = (
        '{"email": "admin' + escape + '@corp.example", "username": "newuser", '
        '"password": "' + PASSWORD + '"}'
    ).encode()
    response = await client.post("/register", content=body, headers=JSON)
    assert response.status_code == 422, response.text
    (error,) = response.json()["detail"]
    assert (error["type"], error["loc"]) == ("string_unicode", ["body"])
    assert await _user_count() == 0


@pytest.mark.parametrize("kind", sorted(FOLDED_TO_ASCII) + sorted(ASCII_ACCEPTED))
async def test_an_address_whose_stored_form_is_ascii_registers(client, kind):
    """The rule judges the normalized address: a fullwidth domain letter or full stop
    and the Kelvin sign are mapped to ASCII by EmailStr, so the account is created
    with, and stores, the ASCII address."""
    raw, stored = {**FOLDED_TO_ASCII, **ASCII_ACCEPTED}[kind]
    response = await _register(client, raw)
    assert response.status_code == 201, response.text
    assert response.json()["email"] == stored
    assert await _emails() == [stored]
    assert stored.isascii()


async def test_a_folded_lookalike_of_an_existing_account_collides(client):
    """A fullwidth domain letter folds to the very address it imitates, so it is the
    ordinary 409 of IAM-REG-3, never a second account."""
    async with TestSessionLocal() as db:
        await create_user(db, "admin@corp.example", "admin", PASSWORD)
    response = await _register(client, "admin@\uff43orp.example")
    assert response.status_code == 409, response.text
    assert await _emails() == ["admin@corp.example"]


ALL_RAW = (
    [raw for raw, _ in REFUSED_BY_THE_RULE.values()]
    + list(REFUSED_BY_EMAILSTR.values())
    + [raw for raw, _ in FOLDED_TO_ASCII.values()]
    + [raw for raw, _ in ASCII_ACCEPTED.values()]
)


@pytest.mark.parametrize("raw", ALL_RAW, ids=[f"case-{i}" for i in range(len(ALL_RAW))])
def test_registration_accepts_an_address_exactly_when_first_login_accepts_its_stored_form(raw):
    """The two paths agree over the whole space: when EmailStr accepts the raw
    address, registration accepts it exactly when a single sign-on first login with
    the stored (normalized) form passes the email checks."""
    try:
        stored = EMAIL_STR.validate_python(raw)
    except ValidationError:
        return  # EmailStr's own refusal; neither path stores anything for it.
    try:
        RegisterRequest(email=raw, username="newuser", password=PASSWORD)
        registration_accepts = True
    except ValidationError:
        registration_accepts = False
    login = FederatedLogin(
        issuer="https://idp.example.test",
        subject="sub-1",
        email=stored,
        email_verified=True,
        username="newuser",
        full_name=None,
    )
    first_login_accepts = auth_service._first_login_refusal(login) is None
    assert registration_accepts == first_login_accepts


async def test_an_existing_account_with_a_non_ascii_email_still_signs_in(client):
    """Accounts created before the rule (or by LDAP, which it does not cover) are not
    affected: the login body takes the email as a plain string, so a stored
    non-ASCII email signs in as before."""
    stored = "\u0430dmin@b\u00fccher.example"
    async with TestSessionLocal() as db:
        await create_user(db, stored, "legacy", PASSWORD)
    response = await client.post("/login", json={"email": stored, "password": PASSWORD})
    assert response.status_code == 200, response.text
    assert response.json()["access_token"]
