"""app.services.oidc_service, the OpenID Connect relying-party protocol (ADR 0016
phase 1, issue #37). Unit level: no route exists yet.

Every test runs against a fake identity provider behind `httpx.MockTransport`
(the module's `transport` seam) with a controlled clock (the `clock` seam); no
real network. Keys are generated per session; no key material is committed.

What is pinned:

- ID-token verification refuses a token when exactly one thing is wrong, one
  case per rule (`test_each_id_token_rule_refuses_a_token_otherwise_valid`),
  each case built from the token `test_the_baseline_token_verifies` accepts,
  plus the algorithm-confusion cases (`none`, HS keyed by the client secret or
  the public key PEM, another asymmetric algorithm, a key of the wrong type);
- discovery, JWKS, and the token endpoint fail closed, each failure class with
  its own reason, and no failure is cached (the next call fetches again);
- only `OidcUnavailableError` or `OidcRejectedError` ever leaves an entry point
  for provider-shaped input: `test_a_hostile_shape_yields_only_the_two_error_classes`
  feeds every endpoint every body shape and every field the code reads every
  hostile JSON value (856 cases, `test_the_hostile_shape_table_size`), each
  mapped to the outcome the documented rule names;
- each body is bounded in bytes (issue #1396): at its ceiling it is read, one byte
  over it is refused, whatever its Content-Length says, a declared length over
  the ceiling is refused unread, a compressed body is refused undecoded, and a
  JWKS over 100 keys is refused before any key is built;
- each request is cut at the overall deadline even when the server never
  answers or stalls mid-body (`test_a_request_that_never_completes_is_cut_at_the_deadline`);
- discovery and JWKS are cached for 3600 s, and an unknown `kid` refetches the
  JWKS at most once per 60 s, concurrent misses included;
- the authorization URL carries exactly the ADR's parameters, with S256 PKCE
  and state, nonce, and verifier drawn from `secrets` at the ADR's sizes;
- the token request is the ADR's form with `client_secret_basic`, both halves
  form-urlencoded;
- log hygiene: the `idp` fixture formats EVERY log record a test produced
  through `JSONFormatter` and fails the test when any secret or provider text
  appears (client secret, code, verifier, nonce, state, ID token, IdP access
  token, error description, response body, claim values, key id), so every
  success and failure path below is also a hygiene test; each failure test
  also checks the exception's `str()` and `repr()`, that it has no cause, and
  that any context it was raised in is suppressed (`from None`).
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import gzip
import hashlib
import hmac
import json
import logging
import platform
import ssl
import string
import threading
import tracemalloc
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import jwt
import pytest
from app.config import settings
from app.services import oidc_service
from app.services.oidc_service import (
    AuthorizationRequest,
    OidcRejectedError,
    OidcUnavailableError,
    VerifiedIdToken,
)
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import NameOID
from herd_common.logging import JSONFormatter
from httpx import _decoders
from jwt.warnings import InsecureKeyLengthWarning

from tests._oidc_transport import TRANSPORT_READ_BYTES, StreamingMockTransport

ISSUER = "https://idp.test/realms/herd"
DISCOVERY_URL = ISSUER + "/.well-known/openid-configuration"
AUTHORIZATION_ENDPOINT = ISSUER + "/protocol/openid-connect/auth"
TOKEN_ENDPOINT = ISSUER + "/protocol/openid-connect/token"
JWKS_URI = ISSUER + "/protocol/openid-connect/certs"
# A space and a slash, so form-urlencoding the Basic credentials is visible.
CLIENT_ID = "herd client/1"
REDIRECT_URI = "https://herd.test/api/auth/oidc/callback"

# Secret or provider-sent values. None may appear in any log record, and none
# but the claims may leave the module except inside the returned dataclass.
CLIENT_SECRET = "SENTINEL-client-secret:with+odd/chars%"
CODE = "SENTINEL-authorization-code"
VERIFIER = "SENTINEL-verifier-" + "v" * 46
NONCE = "SENTINEL-nonce-of-the-flow"
IDP_ACCESS_TOKEN = "SENTINEL-idp-access-token"
IDP_ERROR_TEXT = "SENTINEL-idp-error-description"
IDP_BODY_TEXT = "SENTINEL-idp-raw-body"
SUBJECT = "SENTINEL-subject-1"
EMAIL = "sentinel-email@example.test"
USERNAME = "SENTINEL-username"
FULL_NAME = "SENTINEL-full-name"
KID = "SENTINEL-kid-1"

SECRETS = [
    CLIENT_SECRET,
    CODE,
    VERIFIER,
    NONCE,
    IDP_ACCESS_TOKEN,
    IDP_ERROR_TEXT,
    IDP_BODY_TEXT,
    SUBJECT,
    EMAIL,
    USERNAME,
    FULL_NAME,
    KID,
    "SENTINEL",
]


# --- keys, tokens, and the fake provider ---


@pytest.fixture(scope="module")
def keys() -> dict:
    return {
        "rsa": rsa.generate_private_key(public_exponent=65537, key_size=2048),
        "rsa_rotated": rsa.generate_private_key(public_exponent=65537, key_size=2048),
        "attacker": rsa.generate_private_key(public_exponent=65537, key_size=2048),
        "rsa_1024": rsa.generate_private_key(public_exponent=65537, key_size=1024),
        "P-256": ec.generate_private_key(ec.SECP256R1()),
        "P-384": ec.generate_private_key(ec.SECP384R1()),
        "P-521": ec.generate_private_key(ec.SECP521R1()),
    }


def public_jwk(private_key, kid: str, **members) -> dict:
    public = private_key.public_key()
    if isinstance(public, rsa.RSAPublicKey):
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(public))
    else:
        jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(public))
    jwk["kid"] = kid
    jwk.update(members)
    return jwk


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def base_claims() -> dict:
    now = int(datetime.now(UTC).timestamp())
    return {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": SUBJECT,
        "exp": now + 300,
        "iat": now,
        "nonce": NONCE,
        "email": EMAIL,
        "email_verified": True,
        "preferred_username": USERNAME,
        "name": FULL_NAME,
    }


def signed_raw(keys: dict, payload: bytes, header: bytes | None = None) -> str:
    """A compact RS256 JWS over exact payload (and header) bytes, signed with the
    provider's key, for shapes `jwt.encode` cannot produce."""
    if header is None:
        header = json.dumps({"alg": "RS256", "typ": "JWT", "kid": KID}).encode()
    signing_input = f"{_b64(header)}.{_b64(payload)}".encode()
    signature = keys["rsa"].sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input.decode()}.{_b64(signature)}"


@dataclass
class TokenSpec:
    """How to build one ID token; the default is a valid RS256 token."""

    claims: dict = field(default_factory=base_claims)
    kid: str | None = KID
    algorithm: str = "RS256"
    signer: str = "rsa"
    hmac_secret: bytes | None = None
    unsigned: bool = False
    tamper_sub: bool = False
    header_extra: dict = field(default_factory=dict)
    raw: str | None = None

    def build(self, keys: dict) -> str:
        if self.raw is not None:
            return self.raw
        header = {"alg": self.algorithm, "typ": "JWT"}
        if self.kid is not None:
            header["kid"] = self.kid
        if self.unsigned or self.hmac_secret is not None:
            if self.unsigned:
                header["alg"] = "none"
            head = _b64(json.dumps(header).encode())
            body = _b64(json.dumps(self.claims).encode())
            if self.unsigned:
                return f"{head}.{body}."
            digest = {"HS256": hashlib.sha256, "HS384": hashlib.sha384, "HS512": hashlib.sha512}
            mac = hmac.new(
                self.hmac_secret, f"{head}.{body}".encode(), digest[self.algorithm]
            ).digest()
            return f"{head}.{body}.{_b64(mac)}"
        extra_headers = {"kid": self.kid} if self.kid is not None else {}
        extra_headers.update(self.header_extra)
        if self.signer == "rsa_1024":
            with pytest.warns(InsecureKeyLengthWarning):
                token = jwt.encode(
                    self.claims, keys[self.signer], algorithm=self.algorithm, headers=extra_headers
                )
        else:
            token = jwt.encode(
                self.claims, keys[self.signer], algorithm=self.algorithm, headers=extra_headers
            )
        if self.tamper_sub:
            head, _, signature = token.split(".")
            forged = dict(self.claims, sub="SENTINEL-someone-else")
            token = f"{head}.{_b64(json.dumps(forged).encode())}.{signature}"
        return token


def token_answer(id_token: str | None) -> bytes:
    """The fake provider's 200 token answer, exactly as `FakeIdP.handler` sends it.
    json.dumps escapes non-ASCII (a lone surrogate included) as httpx's json= would
    not."""
    body = {"access_token": IDP_ACCESS_TOKEN, "token_type": "Bearer", "id_token": id_token}
    return json.dumps(body).encode()


def json_response(document: Any, status: int = 200) -> httpx.Response:
    """A JSON answer encoded with json.dumps (ASCII-escaped), so a lone surrogate
    in a test document reaches the code under test instead of failing here."""
    return httpx.Response(
        status, content=json.dumps(document).encode(), headers={"content-type": "application/json"}
    )


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


class FakeIdP:
    """The provider's three endpoints. `overrides[name]` replaces an endpoint's
    answer with a callable taking the request (it may raise a transport error)."""

    def __init__(self, keys: dict):
        self.keys = keys
        self.discovery: Any = {
            "issuer": ISSUER,
            "authorization_endpoint": AUTHORIZATION_ENDPOINT,
            "token_endpoint": TOKEN_ENDPOINT,
            "jwks_uri": JWKS_URI,
            "end_session_endpoint": ISSUER + "/protocol/openid-connect/logout",
            "response_types_supported": ["code", "id_token", "code id_token"],
            "code_challenge_methods_supported": ["plain", "S256"],
            "id_token_signing_alg_values_supported": ["RS256"],
        }
        self.jwks: Any = {"keys": [public_jwk(keys["rsa"], KID)]}
        self.id_token: str | None = None
        self.overrides: dict[str, Any] = {}
        self.requests: list[httpx.Request] = []
        self.counts = {"discovery": 0, "jwks": 0, "token": 0, "other": 0}

    def use_token(self, spec: TokenSpec | None = None) -> str:
        self.id_token = (spec or TokenSpec()).build(self.keys)
        return self.id_token

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        name = {DISCOVERY_URL: "discovery", JWKS_URI: "jwks", TOKEN_ENDPOINT: "token"}.get(
            str(request.url), "other"
        )
        self.counts[name] += 1
        if name in self.overrides:
            return self.overrides[name](request)
        if name == "discovery":
            return json_response(self.discovery)
        if name == "jwks":
            return json_response(self.jwks)
        if name == "token":
            return httpx.Response(
                200,
                content=token_answer(self.id_token),
                headers={"content-type": "application/json"},
            )
        return httpx.Response(404, text=IDP_BODY_TEXT)


def secret_findings(texts: list[str], extra: list[str] = ()) -> list[str]:
    needles = SECRETS + [s for s in extra if s]
    return [f"{needle!r} in {text}" for text in texts for needle in needles if needle in text]


@pytest.fixture
def idp(monkeypatch, keys, caplog):
    """OIDC mode with a complete configuration, the fake provider on the
    transport seam, a controlled clock, empty caches, and the log check."""
    caplog.set_level(logging.DEBUG)
    for name, value in {
        "auth_method": "oidc",
        "oidc_issuer": ISSUER,
        "oidc_client_id": CLIENT_ID,
        "oidc_client_secret": CLIENT_SECRET,
        "oidc_redirect_uri": REDIRECT_URI,
        "oidc_scopes": "openid email profile",
        "oidc_id_token_algorithm": "RS256",
        "oidc_username_claim": "preferred_username",
        "oidc_email_claim": "email",
        "oidc_require_https": True,
        "oidc_ca_cert": "",
    }.items():
        monkeypatch.setattr(settings, name, value, raising=False)
    fake = FakeIdP(keys)
    fake.clock = FakeClock()
    fake.extra_secrets = []
    monkeypatch.setattr(oidc_service, "transport", StreamingMockTransport(fake.handler))
    monkeypatch.setattr(oidc_service, "clock", fake.clock)
    oidc_service.reset_caches()
    yield fake
    oidc_service.reset_caches()
    formatter = JSONFormatter("auth")
    # In a fixture's teardown caplog.records holds only the teardown phase.
    phases = [*caplog.get_records("setup"), *caplog.get_records("call")]
    formatted = [formatter.format(record) for record in phases]
    extra = fake.extra_secrets + ([fake.id_token] if fake.id_token else [])
    assert secret_findings(formatted, extra) == []


def assert_clean_error(error: Exception, idp: FakeIdP | None = None) -> None:
    texts = [str(error), repr(error), *(str(arg) for arg in error.args)]
    extra = (idp.extra_secrets + [idp.id_token or ""]) if idp is not None else []
    assert secret_findings(texts, extra) == []
    # `raise ... from None` sets __suppress_context__; without it an exception
    # raised while handling another carries that one as __context__.
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__ is True


def failure_records(caplog, action: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "action", None) == action]


async def redeem() -> VerifiedIdToken:
    return await oidc_service.redeem_code(CODE, VERIFIER, NONCE)


async def expect_rejected(idp, caplog, reason: str, error_class: str | None = None):
    with pytest.raises(OidcRejectedError) as exc_info:
        await redeem()
    assert exc_info.value.reason == reason
    assert str(exc_info.value) == f"single sign-on refused ({reason})"
    assert_clean_error(exc_info.value, idp)
    records = failure_records(caplog, "oidc_rejected")
    assert [r.reason for r in records] == [reason]
    assert getattr(records[0], "error_class", None) == error_class
    return records[0]


async def expect_unavailable(call, idp, caplog, reason: str):
    with pytest.raises(OidcUnavailableError) as exc_info:
        await call()
    assert exc_info.value.reason == reason
    assert str(exc_info.value) == f"single sign-on unavailable ({reason})"
    assert_clean_error(exc_info.value, idp)
    assert [r.reason for r in failure_records(caplog, "oidc_unavailable")] == [reason]


def raises(error_class):
    def answer(request: httpx.Request) -> httpx.Response:
        raise error_class(IDP_BODY_TEXT, request=request)

    return answer


def answers(status: int, **kwargs):
    return lambda request: httpx.Response(status, **kwargs)


# --- the happy path ---


async def test_the_baseline_token_verifies(idp):
    idp.use_token()
    verified = await redeem()
    assert verified == VerifiedIdToken(
        issuer=ISSUER,
        subject=SUBJECT,
        email=EMAIL,
        email_verified=True,
        username_claim=USERNAME,
        name=FULL_NAME,
    )
    assert idp.counts == {"discovery": 1, "jwks": 1, "token": 1, "other": 0}


@pytest.mark.parametrize("algorithm", oidc_service._KEY_TYPES)
async def test_each_accepted_algorithm_verifies_with_a_key_of_its_type(
    algorithm, idp, keys, monkeypatch
):
    monkeypatch.setattr(settings, "oidc_id_token_algorithm", algorithm)
    signer = {"ES256": "P-256", "ES384": "P-384", "ES512": "P-521"}.get(algorithm, "rsa")
    # No `alg` member, so the pinned setting alone decides (an RSA JWK without
    # one would otherwise default to RS256 in PyJWT).
    idp.jwks = {"keys": [public_jwk(keys[signer], KID)]}
    idp.use_token(TokenSpec(algorithm=algorithm, signer=signer))
    assert (await redeem()).subject == SUBJECT


@pytest.mark.parametrize(
    "changes",
    [
        {"aud": [CLIENT_ID]},
        {"aud": [CLIENT_ID, "other-client"], "azp": CLIENT_ID},
        {"azp": CLIENT_ID},
        # 58 s: just inside the 60 s ID-token leeway, outside the access 10 s.
        {"exp": -58},
        {"iat": 58},
        {"nbf": 58},
        {"jwk_alg": "RS256", "jwk_use": "sig"},
    ],
    ids=[
        "aud-list-of-one",
        "aud-multi-with-azp",
        "azp-equal",
        "exp-inside-leeway",
        "iat-inside-leeway",
        "nbf-inside-leeway",
        "jwk-alg-and-use-matching",
    ],
)
async def test_tokens_inside_every_rule_verify(changes, idp, keys):
    spec = TokenSpec()
    now = int(datetime.now(UTC).timestamp())
    for name, value in changes.items():
        if name == "jwk_alg":
            idp.jwks["keys"][0]["alg"] = value
        elif name == "jwk_use":
            idp.jwks["keys"][0]["use"] = value
        elif name in ("exp", "iat", "nbf"):
            spec.claims[name] = now + value
        else:
            spec.claims[name] = value
    idp.use_token(spec)
    assert (await redeem()).subject == SUBJECT


# --- the refusal matrix: one rule per case, everything else valid ---


def _drop(name):
    def change(spec, idp, keys, monkeypatch):
        spec.claims.pop(name)

    return change


def _claim(name, value):
    def change(spec, idp, keys, monkeypatch):
        if value in ("PAST62", "FUTURE62"):
            now = int(datetime.now(UTC).timestamp())
            # 62 s: just outside the 60 s ID-token leeway, 2 s of margin.
            spec.claims[name] = now - 62 if value == "PAST62" else now + 62
        else:
            spec.claims[name] = value

    return change


def _spec(**attrs):
    def change(spec, idp, keys, monkeypatch):
        for name, value in attrs.items():
            setattr(spec, name, value)

    return change


def _hmac_with(secret_name: str, algorithm: str = "HS256"):
    def change(spec, idp, keys, monkeypatch):
        secret = {
            "client_secret": CLIENT_SECRET.encode(),
            "public_pem": keys["rsa"]
            .public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            ),
            "jwk_n": idp.jwks["keys"][0]["n"].encode(),
        }[secret_name]
        spec.algorithm = algorithm
        spec.hmac_secret = secret

    return change


def _jwk_member(name, value):
    def change(spec, idp, keys, monkeypatch):
        idp.jwks["keys"][0][name] = value

    return change


def _pinned_ps256(spec, idp, keys, monkeypatch):
    monkeypatch.setattr(settings, "oidc_id_token_algorithm", "PS256")


def _kid_names_an_ec_key(spec, idp, keys, monkeypatch):
    idp.jwks = {"keys": [public_jwk(keys["P-256"], KID)]}


def _es256_key_on_another_curve(spec, idp, keys, monkeypatch):
    monkeypatch.setattr(settings, "oidc_id_token_algorithm", "ES256")
    idp.jwks = {"keys": [public_jwk(keys["P-384"], KID)]}
    spec.algorithm = "ES256"
    spec.signer = "P-256"


def _two_keys_share_the_kid(spec, idp, keys, monkeypatch):
    idp.jwks["keys"].append(public_jwk(keys["rsa_rotated"], KID))


def _short_rsa_key(spec, idp, keys, monkeypatch):
    idp.jwks = {"keys": [public_jwk(keys["rsa_1024"], KID)]}
    spec.signer = "rsa_1024"


def _kid_held_by_two_unsuitable_keys(spec, idp, keys, monkeypatch):
    idp.jwks = {
        "keys": [
            public_jwk(keys["rsa"], KID, use="enc"),
            public_jwk(keys["P-256"], KID),
        ]
    }


def _raw_token(make):
    def change(spec, idp, keys, monkeypatch):
        spec.raw = make(keys)

    return change


# (change, reason, the PyJWT class logged for an id_token_invalid reason)
REFUSALS: dict[str, tuple[Any, str, str | None]] = {
    # Signature and key selection.
    "signature-by-another-key": (
        _spec(signer="attacker"),
        "id_token_invalid",
        "InvalidSignatureError",
    ),
    "payload-tampered": (_spec(tamper_sub=True), "id_token_invalid", "InvalidSignatureError"),
    "kid-unknown": (_spec(kid="SENTINEL-kid-unknown"), "unknown_kid", None),
    "kid-missing": (_spec(kid=None), "missing_kid", None),
    "kid-ambiguous": (_two_keys_share_the_kid, "ambiguous_kid", None),
    "jwk-use-enc": (_jwk_member("use", "enc"), "key_use_mismatch", None),
    "jwk-alg-other": (_jwk_member("alg", "RS512"), "key_algorithm_mismatch", None),
    "jwk-kty-ec-for-rs256": (_kid_names_an_ec_key, "key_type_mismatch", None),
    "jwk-curve-p384-for-es256": (_es256_key_on_another_curve, "key_type_mismatch", None),
    "token-malformed": (
        _spec(kid=KID, unsigned=False, hmac_secret=None, claims=None),
        "malformed_token",
        "DecodeError",
    ),
    # Algorithm pin and algorithm confusion.
    "alg-rs384-when-rs256-pinned": (_spec(algorithm="RS384"), "algorithm_mismatch", None),
    "alg-ps256-when-rs256-pinned": (_spec(algorithm="PS256"), "algorithm_mismatch", None),
    "alg-rs256-when-ps256-pinned": (_pinned_ps256, "algorithm_mismatch", None),
    "alg-none": (_spec(unsigned=True), "algorithm_mismatch", None),
    "alg-hs256-keyed-by-client-secret": (_hmac_with("client_secret"), "algorithm_mismatch", None),
    "alg-hs512-keyed-by-client-secret": (
        _hmac_with("client_secret", "HS512"),
        "algorithm_mismatch",
        None,
    ),
    "alg-hs256-keyed-by-public-key-pem": (_hmac_with("public_pem"), "algorithm_mismatch", None),
    "alg-hs256-keyed-by-jwk-modulus": (_hmac_with("jwk_n"), "algorithm_mismatch", None),
    # iss.
    "iss-different": (
        _claim("iss", "https://evil.test/realms/herd"),
        "id_token_invalid",
        "InvalidIssuerError",
    ),
    "iss-trailing-slash": (_claim("iss", ISSUER + "/"), "id_token_invalid", "InvalidIssuerError"),
    "iss-missing": (_drop("iss"), "id_token_invalid", "MissingRequiredClaimError"),
    # aud and azp.
    "aud-another-client": (
        _claim("aud", "other-client"),
        "id_token_invalid",
        "InvalidAudienceError",
    ),
    "aud-list-without-client": (
        _claim("aud", ["other-client", "third"]),
        "id_token_invalid",
        "InvalidAudienceError",
    ),
    "aud-missing": (_drop("aud"), "id_token_invalid", "MissingRequiredClaimError"),
    "azp-missing-with-two-audiences": (
        _claim("aud", [CLIENT_ID, "other-client"]),
        "azp_missing",
        None,
    ),
    "azp-another-client": (_claim("azp", "other-client"), "azp_mismatch", None),
    # Time.
    "exp-past-the-leeway": (_claim("exp", "PAST62"), "id_token_invalid", "ExpiredSignatureError"),
    "exp-missing": (_drop("exp"), "id_token_invalid", "MissingRequiredClaimError"),
    "iat-past-the-leeway": (
        _claim("iat", "FUTURE62"),
        "id_token_invalid",
        "ImmatureSignatureError",
    ),
    "iat-missing": (_drop("iat"), "id_token_invalid", "MissingRequiredClaimError"),
    "nbf-past-the-leeway": (
        _claim("nbf", "FUTURE62"),
        "id_token_invalid",
        "ImmatureSignatureError",
    ),
    # nonce.
    "nonce-different": (_claim("nonce", "SENTINEL-another-nonce"), "nonce_mismatch", None),
    "nonce-prefix-of-expected": (_claim("nonce", NONCE[:-1]), "nonce_mismatch", None),
    "nonce-not-a-string": (_claim("nonce", 12345), "nonce_mismatch", None),
    "nonce-missing": (_drop("nonce"), "id_token_invalid", "MissingRequiredClaimError"),
    # sub.
    "sub-missing": (_drop("sub"), "id_token_invalid", "MissingRequiredClaimError"),
    "sub-empty": (_claim("sub", ""), "subject_invalid", None),
    "sub-not-a-string": (_claim("sub", 42), "id_token_invalid", "InvalidSubjectError"),
    "sub-over-255-characters": (_claim("sub", "S" * 256), "subject_invalid", None),
    "sub-white-space-only": (_claim("sub", " \t "), "subject_invalid", None),
    "sub-with-nul": (_claim("sub", "SENTINEL-a\x00b"), "subject_invalid", None),
    "sub-with-unit-separator": (_claim("sub", "SENTINEL-a\x1fb"), "subject_invalid", None),
    "sub-with-del": (_claim("sub", "SENTINEL-a\x7fb"), "subject_invalid", None),
    "sub-with-lone-surrogate": (_claim("sub", "SENTINEL-a\ud800"), "subject_invalid", None),
    "nonce-lone-surrogate": (_claim("nonce", "\ud800"), "nonce_mismatch", None),
    # Access tokens (RFC 9068) are not ID tokens.
    "typ-at+jwt": (_spec(header_extra={"typ": "at+jwt"}), "access_token_type", None),
    "typ-application-at+jwt-upper-case": (
        _spec(header_extra={"typ": "application/AT+JWT"}),
        "access_token_type",
        None,
    ),
    # Key strength: PyJWT's minimum, enforced for ID tokens.
    "rsa-key-under-2048-bits": (_short_rsa_key, "key_too_short", "InvalidKeyError"),
    # Key selection filters by suitability first.
    "kid-held-only-by-unsuitable-keys": (
        _kid_held_by_two_unsuitable_keys,
        "no_suitable_key",
        None,
    ),
    # Token text PyJWT must never see, or must never get to raise past us.
    "token-not-ascii": (_raw_token(lambda keys: "SENTINEL-\u00e9.a.b"), "malformed_token", None),
    "token-lone-surrogate": (_raw_token(lambda keys: "\ud800.a.b"), "malformed_token", None),
    "token-with-space": (_raw_token(lambda keys: "SENTINEL a.b.c"), "malformed_token", None),
    # Too deep to parse: `test_an_id_token_too_deep_to_parse_is_refused`, at the depth
    # found on the interpreter that runs it (issue #1538).
    "header-not-json": (
        _raw_token(lambda keys: _b64(b"SENTINEL-not-json") + ".e30.c2ln"),
        "malformed_token",
        "DecodeError",
    ),
    "payload-not-json-and-signed": (
        _raw_token(lambda keys: signed_raw(keys, b"SENTINEL-not-json")),
        "id_token_invalid",
        "DecodeError",
    ),
}


@pytest.mark.parametrize("name", sorted(REFUSALS))
async def test_each_id_token_rule_refuses_a_token_otherwise_valid(
    name, idp, keys, monkeypatch, caplog
):
    change, reason, error_class = REFUSALS[name]
    spec = TokenSpec()
    change(spec, idp, keys, monkeypatch)
    if spec.claims is None:
        idp.id_token = "SENTINEL-not-a-jwt"
    else:
        idp.use_token(spec)
    await expect_rejected(idp, caplog, reason, error_class)


def test_the_refusal_matrix_covers_every_id_token_rule():
    """One case for each rule the module refuses with, so a rule added without a
    case, or a case left pointing at a removed reason, fails here."""
    covered = {reason for _, reason, _ in REFUSALS.values()}
    assert covered == {
        "id_token_invalid",
        "unknown_kid",
        "missing_kid",
        "ambiguous_kid",
        "key_use_mismatch",
        "key_algorithm_mismatch",
        "key_type_mismatch",
        "malformed_token",
        "algorithm_mismatch",
        "azp_missing",
        "azp_mismatch",
        "nonce_mismatch",
        "subject_invalid",
        "access_token_type",
        "key_too_short",
        "no_suitable_key",
    }
    pyjwt_classes = {cls for _, reason, cls in REFUSALS.values() if reason == "id_token_invalid"}
    assert pyjwt_classes == {
        "InvalidSignatureError",
        "InvalidIssuerError",
        "InvalidAudienceError",
        "MissingRequiredClaimError",
        "ExpiredSignatureError",
        "ImmatureSignatureError",
        "InvalidSubjectError",
        "DecodeError",
    }


async def test_a_jwk_pyjwt_cannot_load_for_the_pinned_algorithm_is_refused(idp, keys, caplog):
    # An RSA JWK with a damaged modulus: kty fits, PyJWK refuses to load it.
    good = public_jwk(keys["rsa"], KID)
    idp.jwks = {"keys": [dict(good, n="AA"), public_jwk(keys["rsa_rotated"], "other")]}
    idp.use_token()
    await expect_rejected(idp, caplog, "key_unusable", "InvalidKeyError")


# --- email_verified and the optional claims ---


@pytest.mark.parametrize(
    ("value", "expected"),
    [(True, True), (False, False), (None, None), ("true", False), ("false", False), (1, False)],
    ids=["true", "false", "null", "string-true", "string-false", "number"],
)
async def test_email_verified_maps_a_non_boolean_to_false(value, expected, idp):
    spec = TokenSpec()
    spec.claims["email_verified"] = value
    idp.use_token(spec)
    assert (await redeem()).email_verified is expected


async def test_absent_optional_claims_are_none(idp):
    spec = TokenSpec()
    for name in ("email", "email_verified", "preferred_username", "name"):
        spec.claims.pop(name)
    idp.use_token(spec)
    verified = await redeem()
    assert (verified.email, verified.email_verified, verified.username_claim, verified.name) == (
        None,
        None,
        None,
        None,
    )


async def test_non_string_or_empty_optional_claims_are_none(idp):
    spec = TokenSpec()
    spec.claims.update(email=["a@b.test"], preferred_username="", name={"given": "x"})
    idp.use_token(spec)
    verified = await redeem()
    assert (verified.email, verified.username_claim, verified.name) == (None, None, None)


async def test_the_configured_claim_names_are_read(idp, monkeypatch):
    monkeypatch.setattr(settings, "oidc_username_claim", "upn")
    monkeypatch.setattr(settings, "oidc_email_claim", "mail")
    spec = TokenSpec()
    spec.claims.update(upn="SENTINEL-upn", mail="sentinel-mail@example.test")
    idp.use_token(spec)
    verified = await redeem()
    assert (verified.username_claim, verified.email) == (
        "SENTINEL-upn",
        "sentinel-mail@example.test",
    )


# --- discovery fails closed and is never cached ---


def _discovery_change(**changes):
    def change(idp):
        for name, value in changes.items():
            if value is None:
                idp.discovery.pop(name, None)
            else:
                idp.discovery[name] = value

    return change


def _discovery_answer(answer):
    def change(idp):
        idp.overrides["discovery"] = answer

    return change


DISCOVERY_FAILURES = {
    "authorization-endpoint-query-names-state-blank": (
        _discovery_change(authorization_endpoint=AUTHORIZATION_ENDPOINT + "?state=&nonce"),
        "discovery_endpoint_invalid",
    ),
    "authorization-endpoint-bare-fragment": (
        _discovery_change(authorization_endpoint=AUTHORIZATION_ENDPOINT + "#"),
        "discovery_endpoint_invalid",
    ),
    "token-endpoint-userinfo": (
        _discovery_change(token_endpoint="https://u:p@idp.test/token"),
        "discovery_endpoint_invalid",
    ),
    "jwks-uri-non-ascii": (
        _discovery_change(jwks_uri="https://idp.test/c\u00e9rts"),
        "discovery_endpoint_invalid",
    ),
    "token-endpoint-with-space": (
        _discovery_change(token_endpoint="https://idp.test/to ken"),
        "discovery_endpoint_invalid",
    ),
    "token-endpoint-lone-surrogate": (
        _discovery_change(token_endpoint="https://idp.test/\ud800"),
        "discovery_endpoint_invalid",
    ),
    "connect-error": (_discovery_answer(raises(httpx.ConnectError)), "discovery_transport"),
    "connect-timeout": (_discovery_answer(raises(httpx.ConnectTimeout)), "discovery_transport"),
    "read-timeout": (_discovery_answer(raises(httpx.ReadTimeout)), "discovery_transport"),
    "status-500": (_discovery_answer(answers(500, text=IDP_BODY_TEXT)), "discovery_status"),
    "status-404": (_discovery_answer(answers(404, text=IDP_BODY_TEXT)), "discovery_status"),
    "redirect-not-followed": (
        _discovery_answer(answers(302, headers={"Location": ISSUER + "/elsewhere"})),
        "discovery_status",
    ),
    "not-json": (_discovery_answer(answers(200, text=IDP_BODY_TEXT)), "discovery_not_json"),
    "json-array": (_discovery_answer(answers(200, json=[IDP_BODY_TEXT])), "discovery_invalid"),
    "issuer-different": (
        _discovery_change(issuer="https://evil.test/realms/herd"),
        "discovery_issuer_mismatch",
    ),
    "issuer-trailing-slash": (_discovery_change(issuer=ISSUER + "/"), "discovery_issuer_mismatch"),
    "issuer-missing": (_discovery_change(issuer=None), "discovery_issuer_mismatch"),
    "authorization-endpoint-missing": (
        _discovery_change(authorization_endpoint=None),
        "discovery_endpoint_invalid",
    ),
    "token-endpoint-missing": (
        _discovery_change(token_endpoint=None),
        "discovery_endpoint_invalid",
    ),
    "jwks-uri-missing": (_discovery_change(jwks_uri=None), "discovery_endpoint_invalid"),
    "authorization-endpoint-http": (
        _discovery_change(authorization_endpoint="http://idp.test/auth"),
        "discovery_endpoint_invalid",
    ),
    "token-endpoint-http": (
        _discovery_change(token_endpoint="http://idp.test/token"),
        "discovery_endpoint_invalid",
    ),
    "jwks-uri-http": (
        _discovery_change(jwks_uri="http://idp.test/certs"),
        "discovery_endpoint_invalid",
    ),
    "another-endpoint-http": (
        _discovery_change(userinfo_endpoint="http://idp.test/userinfo"),
        "discovery_endpoint_invalid",
    ),
    "token-endpoint-relative": (
        _discovery_change(token_endpoint="/token"),
        "discovery_endpoint_invalid",
    ),
    "token-endpoint-not-a-string": (
        _discovery_change(token_endpoint=443),
        "discovery_endpoint_invalid",
    ),
    "token-endpoint-other-scheme": (
        _discovery_change(token_endpoint="ftp://idp.test/token"),
        "discovery_endpoint_invalid",
    ),
    "authorization-endpoint-fragment": (
        _discovery_change(authorization_endpoint=AUTHORIZATION_ENDPOINT + "#frag"),
        "discovery_endpoint_invalid",
    ),
    "authorization-endpoint-query-names-state": (
        _discovery_change(authorization_endpoint=AUTHORIZATION_ENDPOINT + "?state=fixed"),
        "discovery_endpoint_invalid",
    ),
    "response-types-missing": (
        _discovery_change(response_types_supported=None),
        "discovery_code_flow_unsupported",
    ),
    "response-types-without-code": (
        _discovery_change(response_types_supported=["id_token", "code id_token"]),
        "discovery_code_flow_unsupported",
    ),
    "pkce-methods-without-s256": (
        _discovery_change(code_challenge_methods_supported=["plain"]),
        "discovery_s256_unsupported",
    ),
    "pkce-methods-a-string": (
        _discovery_change(code_challenge_methods_supported="S256"),
        "discovery_s256_unsupported",
    ),
    "pkce-methods-empty": (
        _discovery_change(code_challenge_methods_supported=[]),
        "discovery_s256_unsupported",
    ),
    "pkce-methods-null": (
        lambda idp: idp.discovery.update(code_challenge_methods_supported=None),
        "discovery_s256_unsupported",
    ),
}


@pytest.mark.parametrize("name", sorted(DISCOVERY_FAILURES))
async def test_each_discovery_failure_is_unavailable_and_not_cached(name, idp, caplog):
    change, reason = DISCOVERY_FAILURES[name]
    pristine = dict(idp.discovery)
    change(idp)
    await expect_unavailable(oidc_service.build_authorization_request, idp, caplog, reason)
    assert idp.counts["discovery"] == 1
    assert idp.counts["other"] == 0
    # The provider recovers; the very next call fetches again and succeeds.
    idp.overrides.clear()
    idp.discovery = pristine
    await oidc_service.build_authorization_request()
    assert idp.counts["discovery"] == 2


async def test_a_discovery_outage_is_one_request_for_every_queued_sign_in(idp, monkeypatch):
    """Issue #1397: the failed discovery fetch is shared with the callers already
    queued, so an outage costs one upstream attempt rather than one per waiter.

    Before, each waiter acquired the lock in turn, found nothing stored, and ran
    its own fetch: ten users pressing "Sign in with SSO" at once meant ten
    sequential attempts at a provider that was already down, and the last one
    waited for ten timeouts."""
    attempts = {"discovery": 0}

    async def slow_outage(request: httpx.Request) -> httpx.Response:
        # Suspend first: a handler that raises synchronously lets the first
        # caller finish before the next one is ever scheduled, so nothing queues
        # behind it and the count would be 8 either way.
        attempts["discovery"] += 1
        await asyncio.sleep(0.05)
        raise httpx.ConnectError(IDP_BODY_TEXT, request=request)

    monkeypatch.setattr(oidc_service, "transport", StreamingMockTransport(slow_outage))

    results = await asyncio.gather(
        *(oidc_service.build_authorization_request() for _ in range(8)),
        return_exceptions=True,
    )

    assert all(isinstance(result, OidcUnavailableError) for result in results)
    assert attempts["discovery"] == 1

    # Nothing was stored, so a later sign-in asks the provider again.
    monkeypatch.setattr(oidc_service, "transport", StreamingMockTransport(idp.handler))
    await oidc_service.build_authorization_request()
    assert idp.counts["discovery"] == 1


async def test_a_discovery_document_naming_no_pkce_methods_is_accepted(idp):
    idp.discovery.pop("code_challenge_methods_supported")
    request = await oidc_service.build_authorization_request()
    assert request.url.startswith(AUTHORIZATION_ENDPOINT + "?")


async def test_a_failed_discovery_stops_redeem_before_the_code_is_sent(idp, caplog):
    idp.overrides["discovery"] = answers(503)
    idp.use_token()
    await expect_unavailable(redeem, idp, caplog, "discovery_status")
    assert idp.counts["token"] == 0


async def test_discovery_url_drops_one_trailing_slash_and_compares_the_issuer_exactly(
    idp, monkeypatch
):
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER + "/")
    idp.discovery["issuer"] = ISSUER + "/"
    await oidc_service.build_authorization_request()
    assert [str(r.url) for r in idp.requests] == [DISCOVERY_URL]


async def test_plain_http_is_accepted_only_when_https_is_not_required(idp, monkeypatch, caplog):
    http_issuer = "http://oidc-test:5556/dex"
    monkeypatch.setattr(settings, "oidc_issuer", http_issuer)
    monkeypatch.setattr(settings, "oidc_redirect_uri", "http://herd.test/api/auth/oidc/callback")
    monkeypatch.setattr(settings, "oidc_require_https", False)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == http_issuer + "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": http_issuer,
                    "authorization_endpoint": http_issuer + "/auth",
                    "token_endpoint": http_issuer + "/token",
                    "jwks_uri": http_issuer + "/keys",
                    "response_types_supported": ["code"],
                },
            )
        if url == http_issuer + "/keys":
            return httpx.Response(200, json=idp.jwks)
        return httpx.Response(200, json={"id_token": idp.id_token})

    monkeypatch.setattr(oidc_service, "transport", StreamingMockTransport(handler))
    spec = TokenSpec()
    spec.claims["iss"] = http_issuer
    idp.use_token(spec)
    request = await oidc_service.build_authorization_request()
    assert request.url.startswith(http_issuer + "/auth?")
    assert (await redeem()).issuer == http_issuer


# --- JWKS fails closed and is never cached ---


def _jwks_answer(answer):
    def change(idp):
        idp.overrides["jwks"] = answer

    return change


def _jwks_document(document):
    def change(idp):
        idp.jwks = document

    return change


JWKS_FAILURES = {
    "connect-error": (_jwks_answer(raises(httpx.ConnectError)), "jwks_transport"),
    "read-timeout": (_jwks_answer(raises(httpx.ReadTimeout)), "jwks_transport"),
    "status-500": (_jwks_answer(answers(500, text=IDP_BODY_TEXT)), "jwks_status"),
    "redirect-not-followed": (
        _jwks_answer(answers(301, headers={"Location": ISSUER + "/elsewhere"})),
        "jwks_status",
    ),
    "not-json": (_jwks_answer(answers(200, text=IDP_BODY_TEXT)), "jwks_not_json"),
    "json-array": (_jwks_document([IDP_BODY_TEXT]), "jwks_invalid"),
    "keys-missing": (_jwks_document({"other": []}), "jwks_invalid"),
    "keys-not-a-list": (_jwks_document({"keys": IDP_BODY_TEXT}), "jwks_invalid"),
    "keys-empty": (_jwks_document({"keys": []}), "jwks_invalid"),
    "key-not-an-object": (_jwks_document({"keys": [IDP_BODY_TEXT]}), "jwks_invalid"),
    "no-usable-key": (
        _jwks_document({"keys": [{"kty": "SENTINEL-kty", "kid": KID}]}),
        "jwks_invalid",
    ),
}


@pytest.mark.parametrize("name", sorted(JWKS_FAILURES))
async def test_each_jwks_failure_is_unavailable_and_not_cached(name, idp, caplog):
    change, reason = JWKS_FAILURES[name]
    pristine = idp.jwks
    change(idp)
    idp.use_token()
    await expect_unavailable(redeem, idp, caplog, reason)
    assert idp.counts["jwks"] == 1
    idp.overrides.clear()
    idp.jwks = pristine
    assert (await redeem()).subject == SUBJECT
    assert idp.counts["jwks"] == 2


# --- the token endpoint ---


TOKEN_UNAVAILABLE = {
    "connect-error": (raises(httpx.ConnectError), "token_transport"),
    "read-timeout": (raises(httpx.ReadTimeout), "token_transport"),
    "status-500": (answers(500, text=IDP_BODY_TEXT), "token_status"),
    "status-502": (answers(502, text=IDP_BODY_TEXT), "token_status"),
    "status-503": (answers(503, json={"error": "temporarily_unavailable"}), "token_status"),
    "redirect-not-followed": (answers(302, headers={"Location": ISSUER + "/x"}), "token_status"),
    "not-json": (answers(200, text=IDP_BODY_TEXT), "token_not_json"),
}


@pytest.mark.parametrize("name", sorted(TOKEN_UNAVAILABLE))
async def test_each_token_endpoint_outage_is_unavailable(name, idp, caplog):
    answer, reason = TOKEN_UNAVAILABLE[name]
    idp.overrides["token"] = answer
    await expect_unavailable(redeem, idp, caplog, reason)
    assert idp.counts["other"] == 0


TOKEN_REFUSED = {
    "invalid-grant": (
        answers(400, json={"error": "invalid_grant", "error_description": IDP_ERROR_TEXT}),
        400,
        "invalid_grant",
    ),
    "invalid-client": (answers(401, json={"error": "invalid_client"}), 401, "invalid_client"),
    "unregistered-error-code": (
        answers(400, json={"error": "SENTINEL-custom", "error_description": IDP_ERROR_TEXT}),
        400,
        "other",
    ),
    "text-body": (answers(403, text=IDP_BODY_TEXT), 403, "other"),
}


@pytest.mark.parametrize("name", sorted(TOKEN_REFUSED))
async def test_each_token_endpoint_refusal_is_rejected_with_only_the_registered_code(
    name, idp, caplog
):
    answer, status, oauth_error = TOKEN_REFUSED[name]
    idp.overrides["token"] = answer
    record = await expect_rejected(idp, caplog, "token_refused")
    assert (record.status_code, record.oauth_error) == (status, oauth_error)


@pytest.mark.parametrize(
    "body",
    [{}, {"id_token": ""}, {"id_token": 5}, {"access_token": IDP_ACCESS_TOKEN}, [IDP_BODY_TEXT]],
    ids=["empty", "empty-string", "number", "access-token-only", "json-array"],
)
async def test_a_token_answer_without_an_id_token_is_rejected(body, idp, caplog):
    idp.overrides["token"] = answers(200, json=body)
    await expect_rejected(idp, caplog, "no_id_token")
    assert idp.counts["jwks"] == 0


async def test_the_token_request_is_the_adr_form_with_client_secret_basic(idp):
    idp.use_token()
    await redeem()
    [request] = [r for r in idp.requests if str(r.url) == TOKEN_ENDPOINT]
    assert request.method == "POST"
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert parse_qs(request.content.decode(), keep_blank_values=True) == {
        "grant_type": ["authorization_code"],
        "code": [CODE],
        "redirect_uri": [REDIRECT_URI],
        "code_verifier": [VERIFIER],
    }
    # RFC 6749 section 2.3.1: each half form-urlencoded before the Basic encoding.
    expected = "herd+client%2F1:SENTINEL-client-secret%3Awith%2Bodd%2Fchars%25"
    assert request.headers["authorization"] == (
        "Basic " + base64.b64encode(expected.encode()).decode()
    )
    others = [r for r in idp.requests if r is not request]
    assert [(r.method, str(r.url)) for r in others] == [("GET", DISCOVERY_URL), ("GET", JWKS_URI)]
    assert all("authorization" not in r.headers for r in others)


# --- caching and the unknown-kid refetch floor ---


async def test_discovery_and_jwks_are_cached_for_3600_seconds(idp):
    idp.use_token()
    await redeem()
    idp.clock.now += 3599.9
    await redeem()
    await oidc_service.build_authorization_request()
    assert (idp.counts["discovery"], idp.counts["jwks"]) == (1, 1)
    idp.clock.now += 0.1
    await redeem()
    assert (idp.counts["discovery"], idp.counts["jwks"]) == (2, 2)


async def test_an_unknown_kid_refetches_the_jwks_at_most_once_per_60_seconds(idp, keys, caplog):
    idp.use_token()
    await redeem()
    assert idp.counts["jwks"] == 1
    unknown = TokenSpec(kid="SENTINEL-kid-unknown")

    async def refused_at(offset: float) -> None:
        idp.clock.now = 1000.0 + offset
        idp.use_token(unknown)
        with pytest.raises(OidcRejectedError) as exc_info:
            await redeem()
        assert exc_info.value.reason == "unknown_kid"

    await refused_at(59.9)  # inside the floor of the first fetch: no refetch
    assert idp.counts["jwks"] == 1
    await refused_at(60.0)  # the floor has passed: one refetch, still unknown
    assert idp.counts["jwks"] == 2
    await refused_at(61.0)
    await refused_at(119.9)
    assert idp.counts["jwks"] == 2
    await refused_at(120.0)
    assert idp.counts["jwks"] == 3
    assert len(failure_records(caplog, "oidc_rejected")) == 5


async def test_a_rotated_signing_key_is_picked_up_by_the_refetch(idp, keys):
    idp.use_token()
    await redeem()
    idp.jwks = {"keys": [public_jwk(keys["rsa_rotated"], "SENTINEL-kid-2")]}
    idp.extra_secrets.append("SENTINEL-kid-2")
    idp.clock.now += 61
    idp.use_token(TokenSpec(kid="SENTINEL-kid-2", signer="rsa_rotated"))
    assert (await redeem()).subject == SUBJECT
    assert idp.counts["jwks"] == 2


async def test_concurrent_unknown_kids_share_one_refetch(idp):
    idp.use_token()
    await redeem()
    idp.clock.now += 120
    idp.use_token(TokenSpec(kid="SENTINEL-kid-unknown"))
    results = await asyncio.gather(*(redeem() for _ in range(8)), return_exceptions=True)
    assert all(isinstance(r, OidcRejectedError) and r.reason == "unknown_kid" for r in results)
    assert idp.counts["jwks"] == 2


async def test_a_failed_refetch_is_not_cached_and_still_consumes_the_floor(idp, caplog):
    idp.use_token()
    await redeem()
    idp.clock.now += 61
    idp.overrides["jwks"] = answers(500)
    idp.use_token(TokenSpec(kid="SENTINEL-kid-unknown"))
    with pytest.raises(OidcUnavailableError):
        await redeem()
    assert idp.counts["jwks"] == 2
    # The failure emptied the cache instead of filling it: the next token, a
    # known kid, fetches again (no floor applies to an empty cache).
    idp.overrides.clear()
    idp.use_token()
    assert (await redeem()).subject == SUBJECT
    assert idp.counts["jwks"] == 3


# --- the authorization request ---


async def test_the_authorization_url_carries_exactly_the_adr_parameters(idp):
    request = await oidc_service.build_authorization_request()
    parts = urlsplit(request.url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == AUTHORIZATION_ENDPOINT
    assert parts.fragment == ""
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    assert sorted(name for name, _ in pairs) == sorted(
        [
            "response_type",
            "client_id",
            "redirect_uri",
            "scope",
            "state",
            "nonce",
            "code_challenge",
            "code_challenge_method",
            "response_mode",
        ]
    )
    query = dict(pairs)
    assert query == {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": "openid email profile",
        "state": request.state,
        "nonce": request.nonce,
        "code_challenge": query["code_challenge"],
        "code_challenge_method": "S256",
        "response_mode": "query",
    }
    digest = hashlib.sha256(request.code_verifier.encode("ascii")).digest()
    assert query["code_challenge"] == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    assert "=" not in query["code_challenge"]
    assert request.code_verifier not in request.url


async def test_state_nonce_and_verifier_have_the_adr_sizes(idp):
    request = await oidc_service.build_authorization_request()
    for value in (request.state, request.nonce):
        assert len(value) == 43
        assert len(base64.urlsafe_b64decode(value + "=")) == 32
    unreserved = set(string.ascii_letters + string.digits + "-._~")
    assert len(request.code_verifier) == 64
    assert set(request.code_verifier) <= unreserved


async def test_state_nonce_and_verifier_come_from_secrets(idp, monkeypatch):
    calls: list = []
    real_token_urlsafe = oidc_service.secrets.token_urlsafe
    real_choice = oidc_service.secrets.choice

    def token_urlsafe(nbytes):
        calls.append(("token_urlsafe", nbytes))
        return real_token_urlsafe(nbytes)

    def choice(alphabet):
        calls.append(("choice", alphabet))
        return real_choice(alphabet)

    monkeypatch.setattr(oidc_service.secrets, "token_urlsafe", token_urlsafe)
    monkeypatch.setattr(oidc_service.secrets, "choice", choice)
    await oidc_service.build_authorization_request()
    unreserved = string.ascii_letters + string.digits + "-._~"
    assert calls == [("token_urlsafe", 32), ("token_urlsafe", 32)] + [("choice", unreserved)] * 64


async def test_every_authorization_request_is_fresh(idp):
    requests = [await oidc_service.build_authorization_request() for _ in range(50)]
    for name in ("state", "nonce", "code_verifier"):
        assert len({getattr(r, name) for r in requests}) == 50
    assert idp.counts["discovery"] == 1


async def test_an_authorization_endpoint_query_is_kept_before_the_adr_parameters(idp):
    idp.discovery["authorization_endpoint"] = AUTHORIZATION_ENDPOINT + "?p=b2c_1_signin"
    request = await oidc_service.build_authorization_request()
    pairs = parse_qsl(urlsplit(request.url).query)
    assert pairs[0] == ("p", "b2c_1_signin")
    assert [name for name, _ in pairs[1:]] == list(oidc_service.AUTHORIZATION_PARAMETERS)


def test_the_authorization_request_repr_shows_no_secret():
    request = AuthorizationRequest(
        url="u-SENTINEL", state="s-SENTINEL", nonce="n-SENTINEL", code_verifier="v-SENTINEL"
    )
    assert "SENTINEL" not in repr(request)


def test_the_dataclasses_are_frozen():
    request = AuthorizationRequest(url="u", state="s", nonce="n", code_verifier="v")
    verified = VerifiedIdToken("i", "s", None, None, None, None)
    for obj, name in ((request, "state"), (verified, "subject")):
        with pytest.raises(AttributeError):
            setattr(obj, name, "x")


# --- off outside OIDC mode, and incomplete settings ---


@pytest.mark.parametrize("mode", ["local", "ldap"])
async def test_nothing_is_fetched_outside_oidc_mode(mode, idp, monkeypatch, caplog):
    monkeypatch.setattr(settings, "auth_method", mode)
    await expect_unavailable(oidc_service.build_authorization_request, idp, caplog, "not_enabled")
    caplog.clear()
    await expect_unavailable(redeem, idp, caplog, "not_enabled")
    assert idp.requests == []


@pytest.mark.parametrize(
    ("name", "value", "variable"),
    [
        ("oidc_issuer", "", "OIDC_ISSUER"),
        ("oidc_client_id", " ", "OIDC_CLIENT_ID"),
        ("oidc_client_secret", "", "OIDC_CLIENT_SECRET"),
        ("oidc_redirect_uri", "", "OIDC_REDIRECT_URI"),
        ("oidc_redirect_uri", "https://herd.test/api/auth/oidc/other", "OIDC_REDIRECT_URI"),
        ("oidc_scopes", "email profile", "OIDC_SCOPES"),
        ("oidc_email_claim", "", "OIDC_EMAIL_CLAIM"),
        ("oidc_ca_cert", "/nonexistent/SENTINEL-ca.pem", "OIDC_CA_CERT"),
    ],
)
async def test_incomplete_settings_are_unavailable_before_any_request(
    name, value, variable, idp, monkeypatch, caplog
):
    monkeypatch.setattr(settings, name, value)
    await expect_unavailable(
        oidc_service.build_authorization_request, idp, caplog, "settings_incomplete"
    )
    [record] = failure_records(caplog, "oidc_unavailable")
    assert record.settings == [variable]
    caplog.clear()
    await expect_unavailable(redeem, idp, caplog, "settings_incomplete")
    assert idp.requests == []


@pytest.mark.parametrize(
    "args",
    [("", VERIFIER, NONCE), (CODE, "", NONCE), (CODE, VERIFIER, "")],
    ids=["code", "verifier", "nonce"],
)
async def test_an_empty_input_is_rejected_before_any_request(args, idp, caplog):
    with pytest.raises(OidcRejectedError) as exc_info:
        await oidc_service.redeem_code(*args)
    assert exc_info.value.reason == "missing_input"
    assert_clean_error(exc_info.value, idp)
    assert idp.requests == []


# --- the HTTP client ---


async def test_the_http_client_has_the_adr_timeouts_and_follows_no_redirect(idp):
    async with oidc_service._client() as client:
        assert client.timeout == httpx.Timeout(10.0, connect=5.0)
        assert client.timeout.connect == 5.0
        assert client.timeout.read == 10.0
        assert client.follow_redirects is False
    assert oidc_service.HTTP_TIMEOUT == httpx.Timeout(10.0, connect=5.0)


def _write_ca(path) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "herd test ca")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))


def test_tls_uses_the_system_store_without_a_ca_bundle(idp):
    assert oidc_service._tls_verify() is True


def test_tls_trusts_the_configured_ca_bundle(idp, monkeypatch, tmp_path):
    ca = tmp_path / "ca.pem"
    _write_ca(ca)
    monkeypatch.setattr(settings, "oidc_ca_cert", str(ca))
    context = oidc_service._tls_verify()
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert [c["subject"] for c in context.get_ca_certs()] == [((("commonName", "herd test ca"),),)]


def test_an_unreadable_ca_bundle_is_unavailable(idp, monkeypatch, tmp_path, caplog):
    ca = tmp_path / "ca.pem"
    ca.write_text("SENTINEL not a certificate")
    monkeypatch.setattr(settings, "oidc_ca_cert", str(ca))
    with pytest.raises(OidcUnavailableError) as exc_info:
        oidc_service._tls_verify()
    assert exc_info.value.reason == "ca_cert_unusable"
    assert_clean_error(exc_info.value, idp)
    [record] = failure_records(caplog, "oidc_unavailable")
    assert record.error_class == "SSLError"


# --- log hygiene, the checker itself ---


async def test_the_success_path_logs_no_secret_and_the_check_sees_its_records(idp, caplog):
    # setup_logging holds httpx at WARNING (OPS-LOG-8); lowered here, httpx logs one
    # line per request, so the check below reads real records of every call.
    caplog.set_level(logging.INFO, logger="httpx")
    idp.use_token()
    await oidc_service.build_authorization_request()
    await redeem()
    formatted = [JSONFormatter("auth").format(r) for r in caplog.records]
    assert len(formatted) >= 3
    assert secret_findings(formatted, [idp.id_token]) == []


def test_the_secret_check_finds_a_planted_secret():
    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "code %s", (CODE,), None)
    formatted = JSONFormatter("auth").format(record)
    assert secret_findings([formatted]) != []
    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "m", (), None)
    record.reason = NONCE
    assert secret_findings([JSONFormatter("auth").format(record)]) != []


# --- key selection filters by suitability first ---


@pytest.mark.parametrize(
    "neighbour",
    ["rsa-enc", "ec", "rsa-other-alg"],
)
async def test_a_kid_shared_with_an_unsuitable_key_selects_the_suitable_one(neighbour, idp, keys):
    other = {
        "rsa-enc": public_jwk(keys["rsa_rotated"], KID, use="enc"),
        "ec": public_jwk(keys["P-256"], KID),
        "rsa-other-alg": public_jwk(keys["rsa_rotated"], KID, alg="RS512"),
    }[neighbour]
    idp.jwks = {"keys": [other, public_jwk(keys["rsa"], KID)]}
    idp.use_token()
    assert (await redeem()).subject == SUBJECT


# --- optional claims holding a control character or lone surrogate ---


@pytest.mark.parametrize(
    "value",
    ["SENTINEL-a\x00b", "SENTINEL-a\nb", "SENTINEL-a\x07b", "SENTINEL-a\x9fb", "SENTINEL-a\ud800"],
    ids=["nul", "newline", "bell", "c1-control", "lone-surrogate"],
)
@pytest.mark.parametrize("claim", ["email", "preferred_username", "name"])
async def test_an_optional_claim_with_a_control_character_is_none(claim, value, idp):
    spec = TokenSpec()
    spec.claims[claim] = value
    idp.use_token(spec)
    verified = await redeem()
    field_name = {"email": "email", "preferred_username": "username_claim", "name": "name"}[claim]
    assert getattr(verified, field_name) is None
    assert verified.subject == SUBJECT


# --- the overall request deadline ---


def _never_answers():
    async def answer(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    return answer


def _drips_then_stalls():
    async def body():
        yield b'{"issuer": '
        await asyncio.Event().wait()

    async def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body(), headers={"content-type": "application/json"})

    return answer


def test_the_overall_deadline_is_ten_seconds_beside_the_httpx_timeouts():
    assert oidc_service.HTTP_DEADLINE_SECONDS == 10.0
    assert oidc_service.HTTP_TIMEOUT == httpx.Timeout(10.0, connect=5.0)


@pytest.mark.parametrize("stall", ["no-answer", "body-stalls-after-a-byte"])
@pytest.mark.parametrize(
    ("endpoint", "reason"),
    [("discovery", "discovery_deadline"), ("jwks", "jwks_deadline"), ("token", "token_deadline")],
)
async def test_a_request_that_never_completes_is_cut_at_the_deadline(
    endpoint, reason, stall, idp, monkeypatch, caplog
):
    # The deadline is shortened for the test; its value is pinned above.
    monkeypatch.setattr(oidc_service, "HTTP_DEADLINE_SECONDS", 0.05)
    idp.overrides[endpoint] = _never_answers() if stall == "no-answer" else _drips_then_stalls()
    idp.use_token()
    loop = asyncio.get_running_loop()
    started = loop.time()
    await expect_unavailable(redeem, idp, caplog, reason)
    assert loop.time() - started < 2.0
    # Not cached: the provider recovers and the next call succeeds.
    idp.overrides.clear()
    assert (await redeem()).subject == SUBJECT


# --- response bounds (issue #1396) ---
#
# Each body is read as raw bytes and refused past its ceiling, whatever its
# Content-Length says (absent, too small, unparsable); a declared length over the
# ceiling is refused before the body is read; a body sent with a Content-Encoding
# other than identity is refused, never decoded, so the bytes counted are the bytes
# that would be parsed. The ceilings are fixed constants, pinned here.

ENDPOINT_BOUNDS = {
    "discovery": ("discovery", oidc_service.DISCOVERY_MAX_BYTES),
    "jwks": ("jwks", oidc_service.JWKS_MAX_BYTES),
    "token": ("token", oidc_service.TOKEN_RESPONSE_MAX_BYTES),
}


def test_the_response_bounds_are_the_issue_values():
    assert oidc_service.DISCOVERY_MAX_BYTES == 1024 * 1024
    assert oidc_service.TOKEN_RESPONSE_MAX_BYTES == 1024 * 1024
    assert oidc_service.JWKS_MAX_BYTES == 256 * 1024
    assert oidc_service.JWKS_MAX_KEYS == 100


def _honest_document(idp, endpoint: str) -> bytes:
    if endpoint == "discovery":
        return json.dumps(idp.discovery).encode()
    if endpoint == "jwks":
        return json.dumps(idp.jwks).encode()
    return json.dumps({"access_token": IDP_ACCESS_TOKEN, "id_token": idp.id_token}).encode()


def _padded(document: bytes, size: int) -> bytes:
    """`document` followed by JSON white space, `size` bytes in all: still the same
    JSON value, so only its length decides the outcome."""
    assert len(document) <= size
    return document + b" " * (size - len(document))


class _Body:
    """A streamed body (no Content-Length unless the test sets one) that records
    whether any of it was read."""

    def __init__(self, raw: bytes, chunk: int = 4096):
        self.raw = raw
        self.chunk = chunk
        self.read = False

    async def stream(self):
        self.read = True
        for start in range(0, len(self.raw), self.chunk):
            yield self.raw[start : start + self.chunk]


def _streamed(body: _Body, headers: dict | None = None):
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=headers or {}, content=body.stream())

    return answer


async def _redeem_outcome(idp, caplog, endpoint: str, expected_reason: str | None):
    """Redeem a code; on `expected_reason` None it succeeds, else it is unavailable
    with that reason and nothing was cached: with the override removed, the next
    redeem fetches the endpoint again and succeeds."""
    if expected_reason is None:
        assert (await redeem()).subject == SUBJECT
        return
    before = idp.counts[endpoint]
    await expect_unavailable(redeem, idp, caplog, expected_reason)
    assert idp.counts[endpoint] == before + 1
    idp.overrides.clear()
    assert (await redeem()).subject == SUBJECT
    assert idp.counts[endpoint] == before + 2


@pytest.mark.parametrize("chunk", [65536, 4093], ids=["chunks-64k", "chunks-odd"])
@pytest.mark.parametrize("over", [0, 1], ids=["at-the-ceiling", "one-byte-over"])
@pytest.mark.parametrize("endpoint", sorted(ENDPOINT_BOUNDS))
async def test_a_body_at_the_ceiling_is_read_and_one_byte_over_is_refused(
    endpoint, over, chunk, idp, caplog, monkeypatch
):
    """With an honest Content-Length, through the streaming transport cut into
    chunks of two sizes so the count is not aligned with a chunk boundary."""
    prefix, limit = ENDPOINT_BOUNDS[endpoint]
    monkeypatch.setattr(
        oidc_service, "transport", StreamingMockTransport(idp.handler, chunk_size=chunk)
    )
    idp.use_token()
    raw = _padded(_honest_document(idp, endpoint), limit + over)
    idp.overrides[endpoint] = raw_answer(raw)
    await _redeem_outcome(idp, caplog, endpoint, f"{prefix}_too_large" if over else None)


class _SameChunk(httpx.AsyncByteStream):
    """`count` reads of one bytes object made before the measurement starts, so the
    only allocations traced are the reader's own."""

    def __init__(self, chunk: bytes, count: int) -> None:
        self.chunk = chunk
        self.count = count

    async def __aiter__(self):
        for _ in range(self.count):
            yield self.chunk


async def test_a_body_read_at_the_ceiling_is_held_once():
    """IAM-OIDC-40's "at most the ceiling of body bytes, plus the one transport read in
    hand, is held": a body of exactly the ceiling, in 64 KiB reads, peaks under 1.5
    times the ceiling (1.06 times on 3.12.12 and 3.14.3), so `_read_body` hands back
    the buffer it read into and no copy of it. Measured by tracemalloc, which counts
    allocation sizes, not time. Mutation: returning `bytes(body)` holds the buffer and
    its copy at once, 2.06 times the ceiling, and fails."""
    limit = oidc_service.TOKEN_RESPONSE_MAX_BYTES
    chunk = b" " * TRANSPORT_READ_BYTES
    assert limit % len(chunk) == 0
    response = httpx.Response(200, stream=_SameChunk(chunk, limit // len(chunk)))
    tracemalloc.start()
    try:
        body = await oidc_service._read_body(response, limit)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(body) == limit
    assert peak < limit + limit // 2, peak


LYING_LENGTHS = {
    "no-content-length": None,
    "declares-zero": "0",
    "declares-one-byte": "1",
    "declares-the-ceiling": "CEILING",
    "not-a-number": "SENTINEL",
    "negative": "-5",
    "a-list": "10, 10",
}


def _length_header(value: str | None, limit: int) -> dict:
    if value is None:
        return {}
    return {"content-length": str(limit) if value == "CEILING" else value}


@pytest.mark.parametrize("declared", sorted(LYING_LENGTHS))
@pytest.mark.parametrize("endpoint", sorted(ENDPOINT_BOUNDS))
async def test_a_body_over_the_ceiling_is_refused_whatever_its_length_header_says(
    endpoint, declared, idp, caplog
):
    prefix, limit = ENDPOINT_BOUNDS[endpoint]
    idp.use_token()
    headers = _length_header(LYING_LENGTHS[declared], limit)
    body = _Body(_padded(_honest_document(idp, endpoint), limit + 1))
    idp.overrides[endpoint] = _streamed(body, headers)
    await _redeem_outcome(idp, caplog, endpoint, f"{prefix}_too_large")


@pytest.mark.parametrize("declared", sorted(LYING_LENGTHS))
@pytest.mark.parametrize("endpoint", sorted(ENDPOINT_BOUNDS))
async def test_a_body_at_the_ceiling_is_read_whatever_its_length_header_says(
    endpoint, declared, idp, caplog
):
    """A Content-Length at or under the ceiling, or one that is not a count, is not
    trusted either way: the streamed count decides, and an honest body passes."""
    _, limit = ENDPOINT_BOUNDS[endpoint]
    idp.use_token()
    headers = _length_header(LYING_LENGTHS[declared], limit)
    body = _Body(_padded(_honest_document(idp, endpoint), limit))
    idp.overrides[endpoint] = _streamed(body, headers)
    await _redeem_outcome(idp, caplog, endpoint, None)
    assert body.read


@pytest.mark.parametrize(
    "declared", ["CEILING+1", "9" * 5000, "0" * 50 + "CEILING+1"], ids=["one-over", "huge", "zeros"]
)
@pytest.mark.parametrize("endpoint", sorted(ENDPOINT_BOUNDS))
async def test_a_declared_length_over_the_ceiling_is_refused_before_the_body_is_read(
    endpoint, declared, idp, caplog
):
    """Even when the body itself is small: the declaration is refused as it stands,
    and not one byte of the body is read."""
    prefix, limit = ENDPOINT_BOUNDS[endpoint]
    idp.use_token()
    value = declared.replace("CEILING+1", str(limit + 1))
    body = _Body(_honest_document(idp, endpoint))
    idp.overrides[endpoint] = _streamed(body, {"content-length": value})
    await _redeem_outcome(idp, caplog, endpoint, f"{prefix}_too_large")
    assert body.read is False


ENCODINGS = {
    "gzip": gzip.compress,
    "x-gzip": gzip.compress,
    "deflate": zlib.compress,
    "identity, gzip": gzip.compress,
    # A coding httpx does not know, carrying compressed bytes all the same.
    "SENTINEL-unknown": gzip.compress,
}


@pytest.mark.parametrize("bomb", [False, True], ids=["honest-document", "decodes-past-the-ceiling"])
@pytest.mark.parametrize("encoding", sorted(ENCODINGS))
@pytest.mark.parametrize("endpoint", sorted(ENDPOINT_BOUNDS))
async def test_a_compressed_body_is_refused_and_never_decoded(
    endpoint, encoding, bomb, idp, caplog, monkeypatch
):
    """httpx by default offers `gzip, deflate` (and `br` or `zstd` when the brotli or
    zstandard package is installed; the auth image installs neither) and decodes each
    received chunk in full with no output bound: one 64 KiB read of a gzip body
    decodes to about 64 MiB (measured with httpx 0.28.1). Auth asks for identity and
    refuses any other encoding before reading, so a small body that would decode to
    many times the ceiling is never expanded. No decoder runs at all."""
    prefix, limit = ENDPOINT_BOUNDS[endpoint]
    idp.use_token()
    document = _honest_document(idp, endpoint)
    plain = _padded(document, 64 * limit) if bomb else document
    encoded = ENCODINGS[encoding](plain)
    assert len(encoded) <= limit

    def no_decoding(self, data):
        raise AssertionError("a provider body was decoded")

    for decoder in (_decoders.GZipDecoder, _decoders.DeflateDecoder, _decoders.BrotliDecoder):
        monkeypatch.setattr(decoder, "decode", no_decoding)
    # Served as a stream: a Response built from bytes would be decoded by httpx
    # in the test double itself, before auth ever saw it.
    body = _Body(encoded)
    headers = {"content-encoding": encoding, "content-length": str(len(encoded))}
    idp.overrides[endpoint] = _streamed(body, headers)
    await _redeem_outcome(idp, caplog, endpoint, f"{prefix}_encoded")
    assert body.read is False


@pytest.mark.parametrize(
    "encoding", ["identity", "IDENTITY", ""], ids=["identity", "upper", "empty"]
)
async def test_an_identity_content_encoding_is_read(encoding, idp):
    idp.use_token()
    for endpoint in ENDPOINT_BOUNDS:
        document = _honest_document(idp, endpoint)
        idp.overrides[endpoint] = (
            lambda raw: (
                lambda request: httpx.Response(
                    200, content=raw, headers={"content-encoding": encoding}
                )
            )
        )(document)
    assert (await redeem()).subject == SUBJECT


async def test_every_provider_request_asks_for_an_unencoded_body(idp):
    idp.use_token()
    await redeem()
    assert len(idp.requests) == 3
    assert {r.headers["accept-encoding"] for r in idp.requests} == {"identity"}
    assert {r.headers["accept"] for r in idp.requests} == {"application/json"}


@pytest.mark.parametrize(
    "answer",
    [
        lambda: httpx.Response(
            400,
            content=_padded(
                b'{"error": "invalid_grant"}', oidc_service.TOKEN_RESPONSE_MAX_BYTES + 1
            ),
        ),
        lambda: httpx.Response(
            400,
            content=gzip.compress(b'{"error": "invalid_grant"}'),
            headers={"content-encoding": "gzip"},
        ),
    ],
    ids=["over-the-ceiling", "compressed"],
)
async def test_a_token_refusal_whose_body_is_refused_is_still_token_refused(answer, idp, caplog):
    """A 4xx refuses on its status; a body that cannot be read only loses the code."""
    idp.overrides["token"] = lambda request: answer()
    record = await expect_rejected(idp, caplog, "token_refused")
    assert (record.status_code, record.oauth_error) == (400, "other")


async def test_a_token_refusal_at_the_ceiling_still_reports_its_code(idp, caplog):
    body = _padded(b'{"error": "invalid_grant"}', oidc_service.TOKEN_RESPONSE_MAX_BYTES)
    idp.overrides["token"] = lambda request: httpx.Response(400, content=body)
    record = await expect_rejected(idp, caplog, "token_refused")
    assert (record.status_code, record.oauth_error) == (400, "invalid_grant")


@pytest.mark.parametrize("endpoint", sorted(ENDPOINT_BOUNDS))
async def test_a_non_200_body_is_never_read(endpoint, idp, caplog):
    """A 5xx (and, for discovery and JWKS, any non-200) refuses on its status alone:
    a body far past the ceiling, declared or not, is not read."""
    prefix, limit = ENDPOINT_BOUNDS[endpoint]
    idp.use_token()
    body = _Body(b" " * (4 * limit))

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, content=body.stream())

    idp.overrides[endpoint] = answer
    await expect_unavailable(redeem, idp, caplog, f"{prefix}_status")
    assert body.read is False


def _keys(keys: dict, count: int) -> list[dict]:
    """The provider's signing key and `count - 1` other loadable RSA keys."""
    others = [public_jwk(keys["rsa_rotated"], f"other-{i}") for i in range(count - 1)]
    return [public_jwk(keys["rsa"], KID), *others]


async def test_a_jwks_of_exactly_the_key_bound_is_accepted(idp, keys):
    idp.jwks = {"keys": _keys(keys, oidc_service.JWKS_MAX_KEYS)}
    assert len(json.dumps(idp.jwks)) < oidc_service.JWKS_MAX_BYTES
    idp.use_token()
    assert (await redeem()).subject == SUBJECT


@pytest.mark.parametrize(
    "shape", ["loadable-keys", "empty-objects", "not-objects"], ids=lambda s: s
)
async def test_a_jwks_over_the_key_bound_is_refused_before_any_key_is_built(
    shape, idp, keys, caplog, monkeypatch
):
    """One key over the bound is `jwks_too_many_keys`, before `PyJWKSet.from_dict`
    or any `PyJWK` runs (each would build every key it is given), whatever the
    entries are; nothing is cached."""
    count = oidc_service.JWKS_MAX_KEYS + 1
    entries = {
        "loadable-keys": _keys(keys, count),
        "empty-objects": [{} for _ in range(count)],
        "not-objects": ["SENTINEL-entry"] * count,
    }[shape]
    idp.jwks = {"keys": entries}
    built: list[str] = []
    real_from_dict = jwt.PyJWKSet.from_dict
    real_pyjwk_init = jwt.PyJWK.__init__

    def from_dict(*args, **kwargs):
        built.append("PyJWKSet.from_dict")
        return real_from_dict(*args, **kwargs)

    def pyjwk_init(self, *args, **kwargs):
        built.append("PyJWK")
        real_pyjwk_init(self, *args, **kwargs)

    monkeypatch.setattr(jwt.PyJWKSet, "from_dict", staticmethod(from_dict))
    monkeypatch.setattr(jwt.PyJWK, "__init__", pyjwk_init)
    idp.use_token()
    await expect_unavailable(redeem, idp, caplog, "jwks_too_many_keys")
    assert built == []
    idp.jwks = {"keys": _keys(keys, 2)}
    assert (await redeem()).subject == SUBJECT
    assert idp.counts["jwks"] == 2


# --- the refetch floor while a fetch is in flight ---


async def test_misses_arriving_during_an_in_flight_fetch_older_than_the_floor_refetch_once(idp):
    """A JWKS fetch starts (and stamps the floor) at t=1000 and blocks; two
    misses for an unknown kid arrive at t=1061, past the floor, and queue on the
    cache lock behind it. When it completes, exactly one refetch follows."""
    gate = asyncio.Event()

    async def gated(request: httpx.Request) -> httpx.Response:
        await gate.wait()
        return json_response(idp.jwks)

    idp.overrides["jwks"] = gated
    idp.use_token(TokenSpec(kid="SENTINEL-kid-unknown"))
    first = asyncio.create_task(redeem())
    while idp.counts["jwks"] < 1:
        await asyncio.sleep(0)
    idp.clock.now += 61
    later = [asyncio.create_task(redeem()) for _ in range(2)]
    for _ in range(20):
        await asyncio.sleep(0)
    assert idp.counts["jwks"] == 1
    gate.set()
    results = await asyncio.gather(first, *later, return_exceptions=True)
    assert all(isinstance(r, OidcRejectedError) and r.reason == "unknown_kid" for r in results)
    assert idp.counts["jwks"] == 2


# --- hostile shapes: only the two error classes ever leave an entry point ---
#
# Every endpoint gets every body shape, and every field the code reads gets
# every hostile JSON value, spliced in as raw JSON bytes so shapes json.dumps
# cannot produce (depth, numbers past the digit limit) reach the code. The
# outcome must be the one the documented rule names: unavailable when the
# provider could not be read (no usable JSON, a body past its byte ceiling, a
# document that fails validation, a 5xx or other non-200, non-4xx status),
# rejected when it answered and was refused (a 4xx, an answer or token that
# breaks a rule), and never any other exception.
#
# Depth (issue #1538, the docs/specs/TESTING.md rule from #1487): where `json.loads`
# stops is the interpreter's. 3.12 and 3.13 count nesting against a fixed limit
# (about 10,000); 3.14 checks the real C stack, so its depth moves with the build and
# the stack size (3.14.3 parses about 52,000 levels in 8 MiB and 209,000 in 32 MiB,
# 3.14.0 about 43,000 in 8 MiB). So no depth here is a constant: every case runs in a
# thread whose stack the test sets (`_STACK_BYTES`), the deep shapes are built at the
# shallowest depth `json.loads` refuses at the base of such a thread, found by search
# in a fresh thread of its own, and whether a case's document parses is decided by
# parsing that very document in the case's thread, never by a flag in the table. The
# product call runs deeper in its thread's stack than the search ran in its fresh one,
# so it refuses at that depth too (it refuses no later than the search does).
#
# The thread's stack must really be `_STACK_BYTES` (issue #1895). glibc hands a new
# thread a freed stack from its cache when one is at least the size asked for and at
# most four times it, so after another test's threads end with the default 8 MiB, a
# thread asked for 4 MiB can get 8 MiB; 3.14 sizes its check from the stack the thread
# really has, and the search found 43,470 levels on 3.14.0 where a 4 MiB stack gives
# 21,625. `_in_a_thread_with_a_fixed_stack` reads the stack each thread got and runs
# the check only in one that has `_STACK_BYTES`.

# 4 MiB, not the 8 MiB of the herd_common tests: a deep object at the depth an 8 MiB
# thread reaches on 3.14.3 (about 52,000 levels, 310 KB) is past the JWKS ceiling of
# 256 KiB, so the JWKS read would refuse it for size and never reach the parser.
_STACK_BYTES = 4 * 1024 * 1024
# The deepest nesting the search tries: far above any depth a 4 MiB thread reaches on
# the interpreters measured, so reaching it means `json.loads` stopped refusing deep
# values, and the search fails instead of going further.
_DEEPEST_SEARCHED = 2_048_000
_DEPTH_CACHE: dict[tuple[str, int], int] = {}


def _deep_array(depth: int) -> bytes:
    return b"[" * depth + b"]" * depth


def _deep_object(depth: int) -> bytes:
    return b'{"a":' * depth + b"1" + b"}" * depth


DEEP_BUILDERS = {"array": _deep_array, "object": _deep_object}


def _parses(document: bytes) -> bool:
    """Whether `json.loads` accepts `document` here. Only RecursionError and the
    ValueError family refuse; anything else is a fault in the test."""
    try:
        json.loads(document)
    except (ValueError, RecursionError):
        return False
    return True


def _refuses_for_depth(document: bytes) -> bool:
    try:
        json.loads(document)
    except RecursionError:
        return True
    return False


def _shallowest_depth_json_loads_refuses(kind: str) -> int:
    """The smallest nesting depth at which `json.loads` raises RecursionError for the
    `kind` shape at the base of a fresh `_STACK_BYTES` thread, cached per shape.

    The search always runs in a fresh thread of its own, whatever thread calls this
    and however deep its stack already is (a caller inside `asyncio.run`, or inside
    another `_STACK_BYTES` thread, included): a fresh thread's base is the shallowest
    stack any caller can have, so the depth found depends only on the interpreter and
    the stack size, and every call site, which runs deeper than that base, refuses at
    the cached depth too. Measured in the caller's own stack instead, a deep first
    caller would cache a smaller depth that a shallower later caller parses."""
    key = (kind, _STACK_BYTES)
    if key not in _DEPTH_CACHE:
        _DEPTH_CACHE[key] = _depth_in_fresh_threads(kind)
    return _DEPTH_CACHE[key]


def _depth_in_fresh_threads(kind: str) -> int:
    """`_search_depth(kind)` at the base of two fresh `_STACK_BYTES` threads, the larger
    kept: on 3.14.0 the first such thread a process starts refuses a nested array one
    level shallower than every later thread does (21,624 against 21,625), and the depth
    kept must be the one the roomiest thread refuses."""
    return max(_in_a_thread_with_a_fixed_stack(lambda: _search_depth(kind)) for _ in range(2))


def _search_depth(kind: str) -> int:
    """The search behind `_shallowest_depth_json_loads_refuses`, in the calling thread:
    double until `json.loads` refuses the `kind` shape for depth, then bisect."""
    build = DEEP_BUILDERS[kind]
    fits, too_deep = 0, 1_000
    while not _refuses_for_depth(build(too_deep)):
        fits, too_deep = too_deep, too_deep * 2
        assert too_deep <= _DEEPEST_SEARCHED, "json.loads parsed every depth searched"
    while too_deep - fits > 1:
        middle = (fits + too_deep) // 2
        if _refuses_for_depth(build(middle)):
            too_deep = middle
        else:
            fits = middle
    return too_deep


# The most threads `_in_a_thread_with_a_fixed_stack` starts for one check. Each one
# whose stack is larger than asked is held until the check ends, so the C library
# cannot hand that stack out again; glibc's cache of freed stacks holds 40 MiB by
# default, at most ten stacks it would hand to a 4 MiB request.
_MAX_STACK_TRIES = 32


def _thread_stack_bytes() -> int | None:
    """The calling thread's stack size as the C library reports it
    (`pthread_getattr_np`, the call CPython 3.14 sizes its stack check from), or None
    where the C library is not glibc or has no such call: the stack cache this check
    exists for is glibc's, and only glibc reports exactly the size asked, so elsewhere
    the check runs as before and no ctypes call is made."""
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
    """One thread `_in_a_thread_with_a_fixed_stack` started: whether its stack is
    `_STACK_BYTES` (`fits`, set before `decided`), and what its check returned or
    raised; an error reading the stack size is raised too, set before `decided`."""

    decided: threading.Event = field(default_factory=threading.Event)
    fits: bool = False
    results: list = field(default_factory=list)
    raised: list = field(default_factory=list)


def _start_with_a_fixed_stack(
    check, release: threading.Event
) -> tuple[threading.Thread, _StackTry]:
    """Start a thread asked for a `_STACK_BYTES` stack. If it got that stack it runs
    `check()`; if not, it waits for `release` without running anything."""
    attempt = _StackTry()

    def run() -> None:
        try:
            size = _thread_stack_bytes()
            attempt.fits = size is None or size == _STACK_BYTES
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

    previous = threading.stack_size(_STACK_BYTES)
    try:
        thread = threading.Thread(target=run)
        thread.start()
    finally:
        threading.stack_size(previous)
    attempt.decided.wait()
    return thread, attempt


def _in_a_thread_with_a_fixed_stack(check):
    """Run `check()` in a thread whose stack is `_STACK_BYTES` and return its result;
    re-raise what it raised (the `services/common/tests/test_validation_errors.py`
    pattern, so `ulimit -s` cannot move a depth either). A thread the C library gave
    a larger stack (a cached one, see the depth notes above) runs nothing and is held
    until the check ends, and another is started (issue #1895)."""
    release = threading.Event()
    held: list[threading.Thread] = []
    try:
        for _ in range(_MAX_STACK_TRIES):
            thread, attempt = _start_with_a_fixed_stack(check, release)
            if not attempt.fits and not attempt.raised:
                held.append(thread)
                continue
            thread.join()
            if attempt.raised:
                raise attempt.raised[0]
            return attempt.results[0]
        raise AssertionError(f"no thread got a {_STACK_BYTES}-byte stack in {_MAX_STACK_TRIES}")
    finally:
        release.set()
        for thread in held:
            thread.join()


def _deep(kind: str) -> bytes:
    """The `kind` shape at the shallowest depth `json.loads` refuses at the base of a
    fresh `_STACK_BYTES` thread."""
    return DEEP_BUILDERS[kind](_shallowest_depth_json_loads_refuses(kind))


# name: raw bytes, or the name of a deep shape built at run time. Whether json.loads
# accepts each is decided at run time, never recorded here.
BODY_SHAPES: dict[str, bytes | str] = {
    "empty": b"",
    "not-json": b"SENTINEL-not-json",
    "non-utf8": b"\xff\xfe\xfd",
    # json.loads decodes bytes with "surrogatepass": this parses to a string.
    "utf8-encoded-surrogate": b'"\xed\xa0\x80"',
    "deeply-nested-array": "array",
    "deeply-nested-object": "object",
    "integer-past-the-digit-limit": b"1" * 5000,
    "object-with-an-integer-past-the-limit": b'{"x": ' + b"1" * 5000 + b"}",
    "json-null": b"null",
    "json-true": b"true",
    "json-number": b"7",
    "json-string": b'"SENTINEL-scalar"',
    "json-lone-surrogate-string": b'"\\ud800"',
    "json-nan": b"NaN",
    "json-array": b"[]",
    "json-array-of-objects": b"[{}]",
    "json-empty-object": b"{}",
}

# name: raw JSON value, or the name of a deep shape built at run time.
VALUE_SHAPES: dict[str, bytes | str] = {
    "null": b"null",
    "true": b"true",
    "false": b"false",
    "number": b"7",
    "negative": b"-1",
    "float": b"1.5",
    "float-overflow": b"1e999",
    "huge-integer": b"9" * 400,
    "integer-past-the-digit-limit": b"9" * 5000,
    "empty-list": b"[]",
    "list-of-strings": b'["SENTINEL-x"]',
    "list-of-objects": b"[{}]",
    "empty-object": b"{}",
    "nested-object": b'{"a": {"b": []}}',
    "empty-string": b'""',
    "lone-surrogate": b'"\\ud800"',
    "control-character": b'"SENTINEL-a\\u0000b"',
    "non-ascii": b'"SENTINEL-\\u00e9t\\u00e9"',
    "deeply-nested": "array",
}


def _materialize(shape: bytes | str) -> bytes:
    return _deep(shape) if isinstance(shape, str) else shape


PLACEHOLDER = "SENTINEL-PLACEHOLDER-VALUE"


def splice(document: dict, field_name: str, raw_value: bytes) -> bytes:
    """`document` as JSON bytes with `field_name` set to the raw JSON value."""
    placed = dict(document, **{field_name: PLACEHOLDER})
    return json.dumps(placed).encode().replace(json.dumps(PLACEHOLDER).encode(), raw_value)


def raw_answer(body: bytes, status: int = 200):
    return lambda request: httpx.Response(
        status, content=body, headers={"content-type": "application/json"}
    )


async def outcome_of(call, idp) -> str:
    """ "ok", "unavailable", or "rejected"; any other exception fails the test."""
    try:
        await call()
    except OidcUnavailableError as exc:
        assert_clean_error(exc, idp)
        return "unavailable"
    except OidcRejectedError as exc:
        assert_clean_error(exc, idp)
        return "rejected"
    return "ok"


UNAVAILABLE = frozenset({"unavailable"})
REJECTED = frozenset({"rejected"})
OK = frozenset({"ok"})
OK_OR_REJECTED = frozenset({"ok", "rejected"})
UNAVAILABLE_OR_REJECTED = frozenset({"unavailable", "rejected"})

DISCOVERY_FIELDS = (
    "issuer",
    "authorization_endpoint",
    "token_endpoint",
    "jwks_uri",
    "userinfo_endpoint",
    "response_types_supported",
    "code_challenge_methods_supported",
)
JWK_FIELDS = ("kid", "kty", "alg", "use", "n", "e")
CLAIM_FIELDS = (
    "iss",
    "aud",
    "sub",
    "nonce",
    "azp",
    "exp",
    "iat",
    "nbf",
    "email",
    "email_verified",
    "preferred_username",
    "name",
)
HEADER_FIELDS = ("kid", "alg", "typ")
STATUS_CODES = (100, 199, 201, 204, 299, 301, 399, 400, 401, 404, 499, 500, 502, 599, 999)


def _claim_expectation(field_name: str, value_name: str, parses: bool) -> frozenset:
    if not parses:
        return REJECTED  # the signed payload is not JSON: DecodeError
    if field_name in ("iss", "aud", "nonce"):
        return REJECTED  # no hostile value equals the expected one
    if field_name == "sub":
        return OK if value_name == "non-ascii" else REJECTED
    if field_name == "azp":
        return OK if value_name == "null" else REJECTED
    if field_name in ("exp", "iat", "nbf"):
        return OK_OR_REJECTED  # a huge exp, a past iat, or a past nbf is valid
    return OK  # optional claims map a hostile value to None (or False)


def _hostile_cases() -> dict[str, tuple]:
    """name: (kind, shape name, detail). The shape's bytes and the expected outcome
    are worked out when the case runs (`_arrange`)."""
    cases: dict[str, tuple] = {}
    for name in BODY_SHAPES:
        cases[f"discovery-body-{name}"] = ("discovery-body", name, None)
        cases[f"jwks-body-{name}"] = ("jwks-body", name, None)
    for name in BODY_SHAPES:
        cases[f"token-200-body-{name}"] = ("token-body", name, 200)
        cases[f"token-400-body-{name}"] = ("token-body", name, 400)
        cases[f"token-503-body-{name}"] = ("token-body", name, 503)
        cases[f"id-token-header-{name}"] = ("header-bytes", name, None)
        cases[f"id-token-payload-{name}"] = ("payload-bytes", name, None)
    for status in STATUS_CODES:
        cases[f"token-status-{status}"] = ("token-status", None, status)
    for value_name in VALUE_SHAPES:
        for field_name in DISCOVERY_FIELDS:
            cases[f"discovery-{field_name}-{value_name}"] = (
                "discovery-field",
                value_name,
                field_name,
            )
        cases[f"jwks-keys-{value_name}"] = ("jwks-keys", value_name, None)
        for field_name in JWK_FIELDS:
            for beside in ("alone", "beside-a-valid-key"):
                cases[f"jwk-{field_name}-{value_name}-{beside}"] = (
                    f"jwk-field-{beside}",
                    value_name,
                    field_name,
                )
        cases[f"token-id-token-{value_name}"] = ("token-field", value_name, "id_token")
        for field_name in ("error", "error_description"):
            cases[f"token-400-{field_name}-{value_name}"] = (
                "token-error-field",
                value_name,
                field_name,
            )
        for field_name in CLAIM_FIELDS:
            cases[f"claim-{field_name}-{value_name}"] = ("claim", value_name, field_name)
        for field_name in HEADER_FIELDS:
            cases[f"header-{field_name}-{value_name}"] = ("header-field", value_name, field_name)
    return cases


HOSTILE_CASES = _hostile_cases()


def test_the_hostile_shape_table_size():
    # 17 body shapes, 19 value shapes, 15 statuses; recomputed so a shape or a
    # field added to a table cannot silently drop out of the sweep.
    bodies, values = len(BODY_SHAPES), len(VALUE_SHAPES)
    per_value = len(DISCOVERY_FIELDS) + 1 + 2 * len(JWK_FIELDS) + 1 + 2
    per_value += len(CLAIM_FIELDS) + len(HEADER_FIELDS)
    expected = 2 * bodies + 5 * bodies + len(STATUS_CODES) + values * per_value
    assert len(HOSTILE_CASES) == expected == 856


def _fits(body: bytes, limit: int) -> bool:
    return len(body) <= limit


def _arrange(idp, keys, kind: str, shape_name: str | None, detail) -> frozenset:
    """Install the case's answers on the fake provider and return the outcomes the
    documented rule allows for exactly the bytes installed: each document is parsed
    here, in the case's thread, and each body is measured against its endpoint's
    ceiling (IAM-OIDC-40)."""
    header = {"alg": "RS256", "typ": "JWT", "kid": KID}
    token_limit = oidc_service.TOKEN_RESPONSE_MAX_BYTES
    jwks_limit = oidc_service.JWKS_MAX_BYTES
    if kind == "token-status":
        idp.overrides["token"] = raw_answer(b"", detail)
        return REJECTED if 400 <= detail < 500 else UNAVAILABLE
    body_kinds = ("discovery-body", "jwks-body", "token-body", "header-bytes", "payload-bytes")
    raw = _materialize((BODY_SHAPES if kind in body_kinds else VALUE_SHAPES)[shape_name])
    if kind == "discovery-body":
        idp.overrides["discovery"] = raw_answer(raw)
        return UNAVAILABLE  # no body shape is a valid discovery document
    if kind == "discovery-field":
        idp.overrides["discovery"] = raw_answer(splice(idp.discovery, detail, raw))
        return UNAVAILABLE  # every hostile value breaks a discovery rule
    if kind == "jwks-body":
        idp.overrides["jwks"] = raw_answer(raw)
        return UNAVAILABLE
    if kind == "jwks-keys":
        idp.overrides["jwks"] = raw_answer(splice({}, "keys", raw))
        return UNAVAILABLE
    if kind.startswith("jwk-field-"):
        key = json.loads(splice(public_jwk(keys["rsa"], KID), detail, b'"SENTINEL-slot"'))
        assert key[detail] == "SENTINEL-slot"
        others = (
            [json.dumps(public_jwk(keys["rsa_rotated"], "SENTINEL-other")).encode()]
            if kind.endswith("beside-a-valid-key")
            else []
        )
        hostile = splice(public_jwk(keys["rsa"], KID), detail, raw)
        body = b'{"keys": [' + b", ".join([hostile, *others]) + b"]}"
        idp.overrides["jwks"] = raw_answer(body)
        if not _fits(body, jwks_limit) or not _parses(body):
            return UNAVAILABLE
        return UNAVAILABLE_OR_REJECTED
    if kind == "token-body":
        idp.overrides["token"] = raw_answer(raw, detail)
        if detail == 400:
            return REJECTED  # the status refuses, whatever the body
        if detail == 503:
            return UNAVAILABLE
        if not _fits(raw, token_limit) or not _parses(raw):
            return UNAVAILABLE
        return REJECTED  # JSON with no usable id_token
    if kind == "token-field":
        body = splice({"access_token": "x"}, detail, raw)
        idp.overrides["token"] = raw_answer(body)
        if not _fits(body, token_limit) or not _parses(body):
            return UNAVAILABLE
        return REJECTED  # no hostile value is a usable ID token
    if kind == "token-error-field":
        idp.overrides["token"] = raw_answer(splice({"error": "invalid_grant"}, detail, raw), 400)
        return REJECTED
    if kind == "claim":
        payload = splice(base_claims(), detail, raw)
        idp.id_token = signed_raw(keys, payload)
        expected = _claim_expectation(detail, shape_name, _parses(payload))
    elif kind == "header-field":
        idp.id_token = signed_raw(
            keys, json.dumps(base_claims()).encode(), splice(header, detail, raw)
        )
        expected = OK_OR_REJECTED if detail == "typ" else REJECTED
    elif kind == "header-bytes":
        idp.id_token = signed_raw(keys, json.dumps(base_claims()).encode(), raw)
        expected = REJECTED
    elif kind == "payload-bytes":
        idp.id_token = signed_raw(keys, raw)
        expected = REJECTED
    else:
        raise AssertionError(kind)
    # The ID token rides in the token answer, which has its own ceiling.
    return expected if _fits(token_answer(idp.id_token), token_limit) else UNAVAILABLE


@pytest.mark.parametrize("name", sorted(HOSTILE_CASES))
def test_a_hostile_shape_yields_only_the_two_error_classes(name, idp, keys):
    kind, shape_name, detail = HOSTILE_CASES[name]

    def check() -> tuple[str, frozenset]:
        expected = _arrange(idp, keys, kind, shape_name, detail)
        if idp.id_token is None:
            idp.use_token()
        return asyncio.run(outcome_of(redeem, idp)), expected

    outcome, expected = _in_a_thread_with_a_fixed_stack(check)
    assert outcome in expected


# --- the real parser's RecursionError, at the depth found here (issue #1538) ---


def test_each_deep_shape_is_refused_at_its_depth_and_parses_one_level_shallower():
    """The search is right: at the depth found `json.loads` raises RecursionError
    (twice, so the answer is stable), and one level shallower it parses."""

    def check() -> None:
        for kind, build in DEEP_BUILDERS.items():
            depth = _shallowest_depth_json_loads_refuses(kind)
            for _ in range(2):
                with pytest.raises(RecursionError):
                    json.loads(build(depth))
            assert _parses(build(depth - 1)), kind

    _in_a_thread_with_a_fixed_stack(check)


def test_the_depth_found_does_not_depend_on_the_callers_stack():
    """The first caller of the search can sit deep in a stack (inside `asyncio.run`,
    inside a `_STACK_BYTES` thread, as the token-answer search does); the depth it
    caches must still be the one a fresh thread finds, or a later caller with a
    shallower stack parses the cached shape instead of refusing it. Mutation: measuring
    in the calling thread (calling `_search_depth(kind)` directly in place of
    `_depth_in_fresh_threads(kind)`) caches a smaller depth here and fails."""
    saved = dict(_DEPTH_CACHE)
    try:
        fresh = {kind: _depth_in_fresh_threads(kind) for kind in DEEP_BUILDERS}

        def check() -> dict[str, int]:
            async def deep_in_a_loop() -> dict[str, int]:
                _DEPTH_CACHE.clear()
                return {kind: _shallowest_depth_json_loads_refuses(kind) for kind in DEEP_BUILDERS}

            return asyncio.run(deep_in_a_loop())

        assert _in_a_thread_with_a_fixed_stack(check) == fresh
    finally:
        _DEPTH_CACHE.clear()
        _DEPTH_CACHE.update(saved)


# Each JSON read in the module, with the real parser refusing for depth: the endpoint,
# its answer, and the outcome and logged reason.
DEEP_READS = {
    "discovery": ("discovery", 200, "unavailable", "discovery_not_json"),
    "jwks": ("jwks", 200, "unavailable", "jwks_not_json"),
    "token-200": ("token", 200, "unavailable", "token_not_json"),
    "token-400": ("token", 400, "rejected", "token_refused"),
}


@pytest.mark.parametrize("kind", sorted(DEEP_BUILDERS))
@pytest.mark.parametrize("read", sorted(DEEP_READS))
def test_every_json_read_maps_the_real_parsers_recursion_error(read, kind, idp, caplog):
    """`_get_json` (discovery, JWKS), `_exchange_code`, and `_oauth_error_code`, each
    handed a body the real `json.loads` refuses with RecursionError in this thread:
    the fixed reason of the documented rule, the class logged where the module logs
    one, nothing else escaping. Mutation: dropping RecursionError from `_JSON_ERRORS`
    lets it escape every one of these."""
    endpoint, status, outcome, reason = DEEP_READS[read]

    def check() -> None:
        body = _deep(kind)
        assert len(body) <= ENDPOINT_BOUNDS[endpoint][1], "the depth path, not the size"
        idp.overrides[endpoint] = raw_answer(body, status)
        idp.use_token()
        assert asyncio.run(outcome_of(redeem, idp)) == outcome

    _in_a_thread_with_a_fixed_stack(check)
    action = "oidc_unavailable" if outcome == "unavailable" else "oidc_rejected"
    [record] = failure_records(caplog, action)
    assert record.reason == reason
    if outcome == "unavailable":
        assert record.error_class == "RecursionError"
    else:
        assert (record.status_code, record.oauth_error) == (400, "other")


def test_the_token_answer_maps_both_sides_of_the_depth_the_product_refuses(idp, caplog):
    """Both sides of the mapping, on this interpreter, at the depth where the product
    itself stops parsing the token answer (found by search through `redeem_code`,
    which runs deeper in the stack than a bare `json.loads`): at that depth the answer
    is `token_not_json` (unavailable, RecursionError logged); one level shallower it
    parses and is judged on its content (`no_id_token`, rejected)."""

    def check() -> tuple[int, int, str, str]:
        async def outcome_at(depth: int) -> str:
            idp.overrides["token"] = raw_answer(_deep_array(depth))
            return await outcome_of(redeem, idp)

        async def search() -> tuple[int, str, str]:
            fits, too_deep = 0, _shallowest_depth_json_loads_refuses("array")
            assert await outcome_at(too_deep) == "unavailable"
            while too_deep - fits > 1:
                middle = (fits + too_deep) // 2
                if await outcome_at(middle) == "unavailable":
                    too_deep = middle
                else:
                    fits = middle
            return too_deep, await outcome_at(too_deep), await outcome_at(too_deep - 1)

        idp.use_token()
        product_depth, at, shallower = asyncio.run(search())
        return product_depth, _shallowest_depth_json_loads_refuses("array"), at, shallower

    product_depth, bare_depth, at, shallower = _in_a_thread_with_a_fixed_stack(check)
    assert 0 < product_depth <= bare_depth
    assert (at, shallower) == ("unavailable", "rejected")
    last_two = [r for r in caplog.records if getattr(r, "action", "").startswith("oidc_")][-2:]
    assert [r.reason for r in last_two] == ["token_not_json", "no_id_token"]
    assert last_two[0].error_class == "RecursionError"


@pytest.mark.parametrize("kind", sorted(DEEP_BUILDERS))
def test_an_id_token_too_deep_to_parse_is_refused(kind, idp, keys, caplog):
    """The two JSON reads inside PyJWT, each at the depth found here: a header PyJWT
    cannot parse is `malformed_token`, a signed payload it cannot parse
    `id_token_invalid`, both DecodeError (PyJWT maps the RecursionError itself)."""

    def check() -> None:
        deep = _deep(kind)
        for token in (_b64(deep) + ".e30.c2ln", signed_raw(keys, deep)):
            idp.id_token = token
            assert asyncio.run(outcome_of(redeem, idp)) == "rejected"

    _in_a_thread_with_a_fixed_stack(check)
    records = failure_records(caplog, "oidc_rejected")
    assert [(r.reason, r.error_class) for r in records] == [
        ("malformed_token", "DecodeError"),
        ("id_token_invalid", "DecodeError"),
    ]
