"""The startup seed's narrow fallback for a reserved or dotless domain (issue #1400,
owner option C, 2026-11-29; IAM-BOOT-7).

Registration refuses `admin@corp.local` and `admin@localhost` (email-validator's
special-use list and its rule that a domain holds a full stop); an Active Directory
site commonly uses `corp.local`, and on a fresh LDAP or OIDC stack the seed is the
only source of a superadmin. So the seed takes such a value after all, and nothing
else registration refuses.

The invariant, over the whole space: the seed accepts a string if and only if
registration accepts it (and then stores what registration stores), or the string
has exactly the narrow shape: ASCII, no white space, one `@`, a part before it that
registration's own field accepts beside `example.com`, a domain of ASCII host-name
labels that is a special-use name or has no full stop, and at most 254 characters
stored. The table below crosses classes of the part before the `@` with classes of
the domain and states each class's expected outcome, so every cell's verdict is
written down, not computed by the code under test. Everything the fallback accepts,
OIDC first login accepts too.
"""

from __future__ import annotations

import logging
import random

import pytest
from app.config import settings
from app.models.user import Role
from app.schemas.auth import (
    SEED_STAND_IN_DOMAIN,
    registration_email_verdict,
    superadmin_seed_email_verdict,
)
from app.services.auth_service import FederatedLogin, _first_login_refusal, create_user
from email_validator import SPECIAL_USE_DOMAIN_NAMES

from tests._harness import TestSessionLocal
from tests.test_seed_superadmin_email import PASSWORD, _rows, _seed, _seed_records

# --- the part before the `@` ---
#
# Each class: the raw part, what registration stores for it beside a routable
# domain (None: refused), and what the fallback stores for it beside a reserved or
# dotless domain (None: refused). The two differ only for a character outside ASCII
# that registration folds to ASCII: the fallback takes ASCII input only.
LOCAL_PARTS = {
    "plain": ("admin", "admin", "admin"),
    "upper-case": ("Admin", "Admin", "Admin"),
    "dotted": ("first.last", "first.last", "first.last"),
    "plus-tag": ("ops+seed_1-x", "ops+seed_1-x", "ops+seed_1-x"),
    "role-mailbox-name": ("Postmaster", "postmaster", "postmaster"),
    "longer-than-64": ("a" * 65, "a" * 65, "a" * 65),
    "quoted": ('"admin"', None, None),
    "quoted-with-at": ('"ad@min"', None, None),
    "leading-dot": (".admin", None, None),
    "two-dots": ("ad..min", None, None),
    "space": ("ad min", None, None),
    "non-ascii-cyrillic": ("\u0430dmin", None, None),
    "non-ascii-folded-kelvin-sign": ("\u212aelvin", "Kelvin", None),
    "empty": ("", None, None),
    "overlong-250": ("a" * 250, None, None),
}

# --- the domain ---
#
# Each class: the raw domain, its kind, and the domain stored. "routable": the
# outcome is registration's; "fallback": the fallback's (a reserved or dotless name
# in ASCII labels); "refused": refused whatever the part before the `@`.
_RESERVED = {
    f"reserved-{name}-subdomain": (f"lab.{name}", "fallback", f"lab.{name}")
    for name in SPECIAL_USE_DOMAIN_NAMES
} | {f"reserved-{name}-alone": (name, "fallback", name) for name in SPECIAL_USE_DOMAIN_NAMES}

DOMAINS = {
    "routable": ("corp.example", "routable", "corp.example"),
    "routable-upper-case": ("CORP.Example", "routable", "corp.example"),
    **_RESERVED,
    "reserved-upper-case": ("CORP.LOCAL", "fallback", "corp.local"),
    "reserved-mixed-case": ("Corp.Local", "fallback", "corp.local"),
    "reserved-deep": ("a.b.corp.local", "fallback", "a.b.corp.local"),
    "reserved-inner-hyphen": ("my-corp.local", "fallback", "my-corp.local"),
    "reserved-digit-first-label": ("1corp.local", "fallback", "1corp.local"),
    "reserved-label-of-63": ("a" * 63 + ".local", "fallback", "a" * 63 + ".local"),
    "dotless": ("intranet", "fallback", "intranet"),
    "dotless-upper-case": ("LocalHost", "fallback", "localhost"),
    "dotless-upper-case-not-special-use": ("Intranet", "fallback", "intranet"),
    "dotless-single-character": ("h", "fallback", "h"),
    "dotless-four-letters": ("herd", "fallback", "herd"),
    # Registration refuses these for two reasons, no dot and a last character
    # that is not a letter (email-validator's top-level rule), so the fallback,
    # which covers a value refused only for being reserved or dotless, does not
    # take them.
    "dotless-ending-in-a-digit": ("server01", "refused", None),
    "dotless-letter-then-digit": ("a1", "refused", None),
    "dotless-exponent-form": ("1e5", "refused", None),
    "dotless-hex-ipv4": ("0x7f000001", "refused", None),
    "dotless-all-digits": ("123", "refused", None),
    "numeric-top-level-label": ("corp.123", "refused", None),
    # Dotted, ASCII labels, not special-use, and refused by registration (its last
    # label must end with a letter): neither path takes these.
    "top-level-label-ending-in-a-digit": ("corp.a1", "refused", None),
    "reserved-name-with-a-digit-after-it": ("corp.local1", "refused", None),
    "reserved-name-as-a-prefix": ("local.corp1", "refused", None),
    # Ends with a reserved name's letters but not after a dot: routable.
    "reserved-name-as-a-suffix-of-a-label": ("corp.notlocal", "routable", "corp.notlocal"),
    "dotted-ipv4": ("192.0.2.1", "refused", None),
    "ipv4-literal": ("[192.0.2.1]", "refused", None),
    "ipv6-literal": ("[IPv6:2001:db8::1]", "refused", None),
    "non-ascii-reserved": ("c\u043erp.local", "refused", None),
    "non-ascii-routable": ("b\u00fccher.example", "refused", None),
    "fullwidth-full-stop-reserved": ("corp\uff0elocal", "refused", None),
    "punycode-reserved": ("xn--bcher-kva.local", "refused", None),
    "punycode-upper-case-reserved": ("XN--BCHER-KVA.local", "refused", None),
    "punycode-routable": ("xn--bcher-kva.example", "refused", None),
    "hyphens-third-and-fourth": ("ab--cd.local", "refused", None),
    "empty": ("", "refused", None),
    "empty-label": ("corp..local", "refused", None),
    "leading-dot": (".corp.local", "refused", None),
    "trailing-dot-reserved": ("corp.local.", "refused", None),
    "trailing-dot-dotless": ("localhost.", "refused", None),
    "leading-hyphen": ("-corp.local", "refused", None),
    "trailing-hyphen": ("corp-.local", "refused", None),
    "dotless-leading-hyphen": ("-intranet", "refused", None),
    "underscore": ("c_rp.local", "refused", None),
    "space": ("corp .local", "refused", None),
    "label-of-64": ("a" * 64 + ".local", "refused", None),
    "overlong-domain": (".".join(["a" * 63] * 4) + ".local", "refused", None),
}


def _expected(local_kind: str, domain_kind: str) -> str | None:
    """The address the seed stores for this cell, or None when it refuses it,
    read off the two classes' stated outcomes."""
    _, on_routable, on_fallback = LOCAL_PARTS[local_kind]
    _, kind, stored_domain = DOMAINS[domain_kind]
    if kind == "routable":
        return None if on_routable is None else f"{on_routable}@{stored_domain}"
    if kind == "fallback":
        return None if on_fallback is None else f"{on_fallback}@{stored_domain}"
    return None


CELLS = [
    pytest.param(local_kind, domain_kind, id=f"{local_kind}@{domain_kind}")
    for local_kind in LOCAL_PARTS
    for domain_kind in DOMAINS
]


def _first_login_accepts(email: str) -> bool:
    login = FederatedLogin(
        issuer="https://idp.example",
        subject="subject-1",
        email=email,
        email_verified=True,
        username="seedadmin",
        full_name="seed admin",
    )
    return _first_login_refusal(login) is None


@pytest.mark.parametrize("local_kind, domain_kind", CELLS)
def test_the_seed_accepts_exactly_registration_or_the_narrow_shape(local_kind, domain_kind):
    """Every cell: the seed's verdict is the one the classes state; a value
    registration accepts is answered exactly as registration answers it; a refused
    value carries registration's own code; and anything the fallback accepts is
    something OIDC first login accepts too, as configured and as stored."""
    raw = f"{LOCAL_PARTS[local_kind][0]}@{DOMAINS[domain_kind][0]}"
    expected = _expected(local_kind, domain_kind)
    registered, registration_code = registration_email_verdict(raw)

    stored, code = superadmin_seed_email_verdict(raw)

    assert stored == expected, repr(raw)
    if registered is not None:
        assert (stored, code) == (registered, None)
    if expected is None:
        assert code == registration_code
        assert code in ("not_an_email", "not_ascii"), (raw, code)
    else:
        assert code is None
        assert stored.isascii()
    if expected is not None and registered is None:
        assert DOMAINS[domain_kind][1] == "fallback"
        assert _first_login_accepts(raw), repr(raw)
        assert _first_login_accepts(stored), repr(stored)


def test_the_table_reaches_every_outcome():
    """The table is not vacuous: it has cells registration accepts, cells only the
    fallback accepts, and refused cells, and every special-use name the validator
    lists is crossed, alone and as a parent domain."""
    outcomes = {"registration": 0, "fallback": 0, "refused": 0}
    for param in CELLS:
        local_kind, domain_kind = param.values
        raw = f"{LOCAL_PARTS[local_kind][0]}@{DOMAINS[domain_kind][0]}"
        if registration_email_verdict(raw)[0] is not None:
            outcomes["registration"] += 1
        elif _expected(local_kind, domain_kind) is not None:
            outcomes["fallback"] += 1
        else:
            outcomes["refused"] += 1
    assert all(outcomes.values()), outcomes
    assert len(_RESERVED) == 2 * len(SPECIAL_USE_DOMAIN_NAMES)


def test_the_special_use_names_are_the_ones_this_rule_was_written_against():
    """email-validator's list decides what "reserved" means here. A release that
    changes it changes which domains the seed takes, so the change must be seen."""
    assert sorted(SPECIAL_USE_DOMAIN_NAMES) == [
        "arpa",
        "invalid",
        "local",
        "localhost",
        "onion",
        "test",
    ]
    assert SEED_STAND_IN_DOMAIN == "example.com"
    assert registration_email_verdict("admin@" + SEED_STAND_IN_DOMAIN) == (
        "admin@example.com",
        None,
    )


# --- whole-string shapes the fallback refuses ---

REFUSED_SHAPES = {
    "no-at-sign": "admin.corp.local",
    "two-at-signs": "a@b@corp.local",
    "at-sign-doubled": "admin@@corp.local",
    "no-local-part": "@corp.local",
    "no-domain": "admin@",
    "display-name": "Admin <admin@corp.local>",
    "angle-brackets-only": "<admin@corp.local>",
    "space-before-at": "admin @corp.local",
    "space-after-at": "admin@ corp.local",
    "leading-space": " admin@corp.local",
    "trailing-space": "admin@corp.local ",
    "tab-inside": "admin@corp\t.local",
    "trailing-newline": "admin@corp.local\n",
    "nul": "admin@corp.local\x00",
    "nul-in-local": "ad\x00min@corp.local",
    "delete-control": "ad\x7fmin@corp.local",
    "unit-separator": "ad\x1fmin@corp.local",
    "lone-surrogate": "ad\udcffmin@corp.local",
    "fullwidth-at-sign": "admin\uff20corp.local",
    "zero-width-space": "ad\u200bmin@corp.local",
}


@pytest.mark.parametrize("raw", list(REFUSED_SHAPES.values()), ids=list(REFUSED_SHAPES))
def test_a_string_outside_the_narrow_shape_stays_refused(raw):
    """Registration refuses each of these, and none has the narrow shape, so the
    seed refuses it with registration's code. The seed trims surrounding white
    space before judging (IAM-BOOT-7), but the judge itself takes none."""
    registered, registration_code = registration_email_verdict(raw)
    assert registered is None
    assert superadmin_seed_email_verdict(raw) == (None, registration_code)


# --- the length bounds of the fallback ---

_DOTLESS = "h"
# Longer than `example.com`, so the address bound, not the stand-in's, decides.
_LONG_RESERVED = "lab-servers.corp.local"


@pytest.mark.parametrize(
    "raw, accepted",
    [
        pytest.param("a" * 231 + "@" + _LONG_RESERVED, True, id="address-of-254"),
        pytest.param("a" * 232 + "@" + _LONG_RESERVED, False, id="address-of-255"),
        pytest.param("a" * 242 + "@" + _DOTLESS, True, id="local-of-242-beside-the-stand-in"),
        pytest.param("a" * 243 + "@" + _DOTLESS, False, id="local-of-243-beside-the-stand-in"),
        pytest.param("a@" + "b" * 63 + ".local", True, id="label-of-63"),
        pytest.param("a@" + "b" * 64 + ".local", False, id="label-of-64"),
        pytest.param("a@" + "b" * 63, True, id="dotless-label-of-63"),
        pytest.param("a@" + "b" * 64, False, id="dotless-label-of-64"),
    ],
)
def test_the_fallback_length_bounds(raw, accepted):
    """The stored address is at most 254 characters (email-validator's
    EMAIL_MAX_LENGTH, registration's bound); the part before the `@` is judged
    beside `example.com`, so it is at most 242; a label is at most 63."""
    stored, code = superadmin_seed_email_verdict(raw)
    assert (stored is not None) is accepted, len(raw)
    if accepted:
        assert stored == raw and code is None
    else:
        assert code == "not_an_email"


@pytest.mark.parametrize(
    "domain",
    ["a-b.local", "a--.local", "ab-c.local", "x.ab-cd.local", "abc--d.local"],
    ids=[
        "hyphen-second",
        "hyphen-third-and-last",
        "hyphen-third",
        "hyphen-third-inner-label",
        "hyphens-fourth-and-fifth",
    ],
)
def test_hyphens_are_refused_only_at_an_end_or_in_both_third_and_fourth_places(domain):
    """`a--.local` ends with a hyphen; every other domain here has its hyphens
    inside a label and not both in its third and fourth places, so it passes."""
    stored, _ = superadmin_seed_email_verdict("admin@" + domain)
    assert (stored is None) is (domain == "a--.local")


def test_the_fallback_is_a_subset_of_first_login_over_a_generated_space():
    """A seeded random walk over a small alphabet of the characters that matter
    (letters of both cases, digits, `-`, `.`, `@`, quotes, brackets, a space, a
    Cyrillic letter) and the domain endings that matter, 4,000 strings: whenever
    registration accepts, the seed's answer is registration's; whenever only the
    fallback accepts, the value is ASCII, holds one `@`, its domain is a
    special-use name or dotless, and OIDC first login accepts it, as configured
    and as stored. No counterexample is allowed."""
    rng = random.Random(1400)
    alphabet = ["a", "B", "7", "-", ".", "@", '"', "[", "]", " ", "+", "_", "\u0430", "x", "n"]
    endings = ["", ".local", ".test", ".example", "localhost", ".onion", ".123", "."]
    fallback_hits = 0
    for _ in range(4000):
        body = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 12)))
        raw = body + rng.choice(endings)
        if "@" not in raw and rng.random() < 0.7:
            raw = "user@" + raw
        registered, _ = registration_email_verdict(raw)
        stored, code = superadmin_seed_email_verdict(raw)
        if registered is not None:
            assert (stored, code) == (registered, None), repr(raw)
            continue
        if stored is None:
            continue
        fallback_hits += 1
        assert raw.isascii() and raw.count("@") == 1, repr(raw)
        domain = stored.split("@")[1]
        assert "." not in domain or any(
            domain == name or domain.endswith("." + name) for name in SPECIAL_USE_DOMAIN_NAMES
        ), repr(raw)
        assert _first_login_accepts(raw), repr(raw)
        assert _first_login_accepts(stored), repr(stored)
    assert fallback_hits > 50


# --- through the seed ---


@pytest.fixture
async def client(make_client):
    async with make_client() as ac:
        yield ac


@pytest.mark.parametrize(
    "raw, stored",
    [
        ("admin@corp.local", "admin@corp.local"),
        ("admin@localhost", "admin@localhost"),
        ("admin@lab.test", "admin@lab.test"),
        ("Admin@CORP.Local", "Admin@corp.local"),
        ("Postmaster@corp.local", "postmaster@corp.local"),
        ("admin@HERD", "admin@herd"),
    ],
    ids=[
        "corp-local",
        "localhost",
        "lab-test",
        "upper-case-domain",
        "role-mailbox-name",
        "upper-case-dotless-not-special-use",
    ],
)
async def test_a_reserved_or_dotless_domain_seeds_the_superadmin(raw, stored, caplog):
    """The account holds the fallback's stored form; no ERROR, and the fixed
    WARNING exactly when the stored form differs from the configured value."""
    from app.main import SEED_EMAIL_STORED_NORMALIZED_LOG

    with caplog.at_level(logging.DEBUG):
        await _seed(raw)

    assert await _rows() == [(stored, Role.SUPERADMIN)]
    messages = [r.getMessage() for r in _seed_records(caplog)]
    assert messages == ([] if stored == raw else [SEED_EMAIL_STORED_NORMALIZED_LOG])


@pytest.mark.parametrize(
    "raw",
    [
        '"admin"@corp.local',
        "admin@corp.local.",
        "admin@xn--bcher-kva.local",
        "\u212aelvin@corp.local",
    ],
    ids=["quoted-local-part", "trailing-dot", "punycode-domain", "non-ascii-local-part"],
)
async def test_a_reserved_domain_value_outside_the_shape_is_the_seed_error(raw, caplog):
    """Refused: no account, the one ERROR of IAM-BOOT-7 with `not_an_email`."""
    with caplog.at_level(logging.DEBUG):
        await _seed(raw)
    assert await _rows() == []
    assert [(r.levelno, r.reason) for r in _seed_records(caplog)] == [
        (logging.ERROR, "not_an_email")
    ]


async def test_surrounding_white_space_is_trimmed_before_the_fallback(caplog):
    with caplog.at_level(logging.DEBUG):
        await _seed("  admin@corp.local\t")
    assert await _rows() == [("admin@corp.local", Role.SUPERADMIN)]
    assert _seed_records(caplog) == []


async def test_a_restart_with_the_same_value_seeds_no_second_user(caplog):
    """The first boot stores `Admin@corp.local`; a second boot with the same
    configured value finds the superadmin and creates nothing, logs nothing."""
    await _seed("Admin@CORP.Local")
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        await _seed("Admin@CORP.Local")
        await _seed("Admin@CORP.Local", username="someoneelse")
    assert await _rows() == [("Admin@corp.local", Role.SUPERADMIN)]
    assert _seed_records(caplog) == []


@pytest.mark.parametrize(
    "configured",
    ["admin@corp.local", "admin@CORP.LOCAL", "admin@Corp.Local"],
    ids=["same-spelling", "upper-case-domain", "mixed-case-domain"],
)
async def test_a_regular_account_holding_the_stored_form_is_found(configured, caplog):
    """IAM-BOOT-2 on the fallback path: the existence check asks for the value as
    configured and the stored form (the domain in lower case), so an account
    holding `admin@corp.local` is found and no second account is created."""
    async with TestSessionLocal() as db:
        await create_user(db, "admin@corp.local", "someone", PASSWORD, Role.USER)

    with caplog.at_level(logging.DEBUG):
        await _seed(configured)

    assert await _rows() == [("admin@corp.local", Role.USER)]
    assert [r.levelno for r in _seed_records(caplog)] == [logging.WARNING]


@pytest.mark.parametrize(
    "existing, configured",
    [
        ("Admin@corp.local", "admin@corp.local"),
        ("admin@corp.local", "Admin@corp.local"),
    ],
    ids=["existing-upper-configured-lower", "existing-lower-configured-upper"],
)
async def test_the_part_before_the_at_compares_exactly_on_the_fallback_path(existing, configured):
    """As on registration's path (IAM-REG-3): `Admin@...` and `admin@...` are two
    accounts, in both directions."""
    async with TestSessionLocal() as db:
        await create_user(db, existing, "someone", PASSWORD, Role.USER)

    await _seed(configured)

    assert sorted(await _rows()) == sorted([(existing, Role.USER), (configured, Role.SUPERADMIN)])


@pytest.mark.parametrize(
    "raw, stored",
    [("admin@corp.local", "admin@corp.local"), ("Admin@CORP.LOCAL", "Admin@corp.local")],
    ids=["as-configured", "upper-case-domain"],
)
async def test_the_seeded_superadmin_signs_in_with_the_stored_form(
    client, monkeypatch, raw, stored
):
    """The stored form signs in at the real login route; a configured spelling that
    differs from it is an unknown email (401)."""
    monkeypatch.setattr(settings, "auth_method", "local", raising=False)
    await _seed(raw)
    ok = await client.post("/login", json={"email": stored, "password": PASSWORD})
    assert ok.status_code == 200, ok.text
    if raw != stored:
        typed = await client.post("/login", json={"email": raw, "password": PASSWORD})
        assert typed.status_code == 401, typed.text
