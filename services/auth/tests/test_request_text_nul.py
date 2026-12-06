"""Every request string the auth service takes is classified, and each one bound for a
text column refuses a NUL character (issue #1764, IAM-TEXT-1).

PostgreSQL refuses a NUL in a bound text value (SQLSTATE 22021), in a write or in a
WHERE clause; SQLite takes one, so these unit tests pin the refusal at the request.
The login identifier is the one exception by decision (IAM-LOGIN-5): the login body
has no NUL check, and an email holding a NUL names no account, so the login is the
ordinary 401 and reads nothing. `CLASSIFICATION` is the space: the walk over the app's
routes (`herd_common.column_text.request_text_fields`) must find exactly these leaves,
and each leaf classified as bound for a text or jsonb column must carry the refusal.
"""

import json
import uuid

import pytest
from app.main import app
from app.models.api_token import ApiToken
from app.models.group import UserGroup
from app.models.ldap_group_mapping import LdapGroupMapping
from app.models.user import Role, User
from app.services import auth_service
from herd_common.column_text import (
    ENCRYPTED_OR_HASHED,
    NOT_STORED,
    OWN_RULE,
    classification_problems,
    column_length,
    nul_text_refusal,
    request_text_fields,
    written_to,
)
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import event, func, select

from tests._harness import TestSessionLocal, engine, mock_user

_HASHED = (ENCRYPTED_OR_HASHED, "hashed before it is looked up (hash_token)")
_IDENTITY_KEY = (
    OWN_RULE,
    "identity_key_part_ok refuses every control character and holds a subject to "
    "SUBJECT_MAX_LENGTH, federated_identities.subject's width (IAM-OIDC-32)",
)
# EmailStr is a type the walk reads no bound on: email-validator holds an address to
# 254 characters, within users.email and contact_email (varchar(255)), which
# `test_an_email_field_is_held_within_its_column` pins.
_EMAIL = (OWN_RULE, "EmailStr refuses U+0000 and an address past 254 characters")
CLASSIFICATION = {
    "RegisterRequest.email": _EMAIL,
    "RegisterRequest.username": written_to(
        User.username, kind=OWN_RULE, note="the username pattern takes no NUL"
    ),
    "RegisterRequest.password": (OWN_RULE, "validate_password refuses a NUL (IAM-HASH-3)"),
    "RegisterRequest.full_name": written_to(User.full_name),
    "LoginRequest.email": (
        OWN_RULE,
        "get_user_by_email reads nothing for a NUL, so the login is the 401 (IAM-LOGIN-5)",
    ),
    "LoginRequest.password": (NOT_STORED, "checked against a hash or the directory"),
    "RefreshRequest.refresh_token": _HASHED,
    "LogoutRequest.refresh_token": _HASHED,
    "ExchangeTokenRequest.token": _HASHED,
    "CreateApiTokenRequest.name": written_to(ApiToken.name),
    "ProfileUpdateRequest.full_name": written_to(User.full_name),
    "ProfileUpdateRequest.contact_email": _EMAIL,
    "ProfileUpdateRequest.phone": written_to(
        User.phone, kind=OWN_RULE, note="PHONE_PATTERN takes no NUL"
    ),
    "GroupCreateRequest.name": written_to(UserGroup.name),
    "GroupCreateRequest.description": written_to(UserGroup.description),
    "GroupUpdateRequest.name": written_to(UserGroup.name),
    "GroupUpdateRequest.description": written_to(UserGroup.description),
    "MappingCreateRequest.group_dn": written_to(LdapGroupMapping.group_dn),
    "FederatedIdentityLinkRequest.issuer": _IDENTITY_KEY,
    "FederatedIdentityLinkRequest.subject": _IDENTITY_KEY,
    "IssuerRewriteRequest.old_issuer": _IDENTITY_KEY,
    "IssuerRewriteRequest.new_issuer": _IDENTITY_KEY,
    "GET /oidc/login query next": (OWN_RULE, "sanitize_next_path drops a control character"),
    "GET /oidc/callback query state": _HASHED,
    "GET /oidc/callback query code": (NOT_STORED, "sent to the provider's token endpoint"),
    "GET /oidc/callback query error": (NOT_STORED, "read as cancelled or failed"),
    "GET /oidc/callback query iss": (NOT_STORED, "compared with the configured issuer"),
}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


@pytest.mark.parametrize("column", [User.email, User.contact_email], ids=str)
def test_an_email_field_is_held_within_its_column(column):
    """The walk reads no bound on `EmailStr`; email-validator's own bound of 254
    characters is what keeps an address within its column (#1803)."""
    longest = 254
    assert longest <= column_length(column)
    domain = ".".join(["d" * 60] * 4)
    address = "a" * (longest - len(domain) - 1) + "@" + domain
    assert len(TypeAdapter(EmailStr).validate_python(address)) == longest
    with pytest.raises(ValidationError) as exc:
        TypeAdapter(EmailStr).validate_python("a" + address)
    assert "The email address is too long" in str(exc.value)


NUL_TEXT = ["\x00", "lab\x00", "\x00lab"]
JSON = {"content-type": "application/json"}


async def _count(model) -> int:
    async with TestSessionLocal() as session:
        return (await session.execute(select(func.count()).select_from(model))).scalar()


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize(
    ("method", "path", "body", "field"),
    [
        ("post", "/groups", lambda t: {"name": t}, "name"),
        ("post", "/groups", lambda t: {"name": "g", "description": t}, "description"),
        ("put", f"/groups/{uuid.uuid4()}", lambda t: {"name": t}, "name"),
        ("put", f"/groups/{uuid.uuid4()}", lambda t: {"description": t}, "description"),
        (
            "post",
            "/tokens",
            lambda t: {"name": t, "principal_id": str(uuid.uuid4()), "role": "user"},
            "name",
        ),
        (
            "post",
            "/admin/ldap-sync/mappings",
            lambda t: {"group_dn": t, "herd_group_id": str(uuid.uuid4())},
            "group_dn",
        ),
        ("patch", "/me/profile", lambda t: {"full_name": t}, "full_name"),
    ],
    ids=[
        "group-create-name",
        "group-create-description",
        "group-update-name",
        "group-update-description",
        "token-name",
        "mapping-group_dn",
        "profile-full_name",
    ],
)
async def test_an_admin_write_with_a_nul_is_a_422_and_stores_nothing(
    make_client, text, method, path, body, field
):
    async with make_client(mock_user(Role.SUPERADMIN)) as client:
        resp = await getattr(client, method)(path, json=body(text))
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", field))
    for model in (UserGroup, ApiToken, LdapGroupMapping, User):
        assert await _count(model) == 0


@pytest.mark.parametrize("text", NUL_TEXT)
async def test_a_registration_with_a_nul_full_name_is_a_422_and_stores_nothing(make_client, text):
    async with make_client() as client:
        resp = await client.post(
            "/register",
            json={
                "email": "nul@example.com",
                "username": "nulname",
                "password": "honest-password",
                "full_name": text,
            },
        )
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", "full_name"))
    assert await _count(User) == 0


@pytest.mark.parametrize("email", ["\x00", "a\x00@example.com", "a@example.com\x00"])
async def test_a_login_email_holding_a_nul_is_the_401_and_reads_nothing(make_client, email):
    statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _record)
    try:
        async with make_client() as client:
            resp = await client.post(
                "/login",
                content=json.dumps({"email": email, "password": "honest-password"}).encode(),
                headers=JSON,
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _record)
    assert (resp.status_code, resp.json()) == (401, {"detail": "Invalid credentials"})
    assert [s for s in statements if "users" in s] == []


async def test_an_email_holding_a_nul_names_no_account_without_a_query():
    class _NoQuery:
        async def execute(self, *args, **kwargs):
            raise AssertionError("an email holding a NUL reads nothing")

    assert await auth_service.get_user_by_email(_NoQuery(), "a\x00@example.com") is None
