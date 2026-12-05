"""Tests for the shared constant-time X-Internal-Token verifier (issue #311).

Pins the fail-closed contract: a correct token passes, a wrong token refuses,
and an unset or empty value on either side (configured or provided) refuses
rather than accidentally matching. Also asserts the implementation actually
calls hmac.compare_digest rather than a plain `==`/`!=`, so a later edit that
reintroduces a non-constant-time comparison fails this test, and that a value of
any content is a plain match or mismatch, never an exception: a non-ASCII
character on either side, and a lone surrogate (which has no UTF-8 encoding).
"""

from unittest.mock import patch

import pytest
from herd_common.internal_auth import internal_token_matches


def test_correct_token_matches():
    assert internal_token_matches("secret-token", "secret-token") is True


def test_wrong_token_does_not_match():
    assert internal_token_matches("wrong-token", "secret-token") is False


def test_empty_configured_token_refuses_even_with_empty_header():
    # A naive `provided == configured` would let an empty header through when
    # the server-side token is unset; this must refuse instead.
    assert internal_token_matches("", "") is False


def test_none_configured_token_refuses():
    assert internal_token_matches("secret-token", None) is False


def test_none_configured_token_refuses_any_provided_value():
    assert internal_token_matches("anything", None) is False


def test_empty_provided_header_refuses():
    assert internal_token_matches("", "secret-token") is False


def test_none_provided_header_refuses():
    assert internal_token_matches(None, "secret-token") is False


def test_prefix_match_does_not_short_circuit_match():
    # A near-miss (long shared prefix) must still refuse; regression guard
    # for any future accidental swap back to a prefix-based check.
    assert internal_token_matches("secret-toke", "secret-token") is False
    assert internal_token_matches("secret-tokenX", "secret-token") is False


def test_uses_constant_time_comparison():
    """Pin the implementation to hmac.compare_digest, not `==`/`!=`.

    A later edit that reverts to a plain string comparison must fail this
    test even though the boolean result would look identical on this input.
    """
    with patch("herd_common.internal_auth.hmac.compare_digest") as mock_compare:
        mock_compare.return_value = True
        result = internal_token_matches("a", "b")
    mock_compare.assert_called_once_with(b"a", b"b")
    assert result is True


@pytest.mark.parametrize(
    "provided",
    ["s\u00e9cret-token", "\u00ff", "secret-token\u00e9", "\u4e2d\u6587", "\U0001f511"],
    ids=["latin-1-inside", "latin-1-alone", "latin-1-suffix", "cjk", "astral"],
)
def test_a_non_ascii_header_is_a_mismatch_not_an_error(provided):
    # compare_digest on two str values raises TypeError when one holds a non-ASCII
    # character; a header Starlette decodes from a non-ASCII byte is one.
    assert internal_token_matches(provided, "secret-token") is False


def test_a_non_ascii_configured_token_matches_the_same_text():
    assert internal_token_matches("s\u00e9cret-\u4e2d", "s\u00e9cret-\u4e2d") is True


@pytest.mark.parametrize(
    "provided",
    ["secret-\u4e2d", "s\u00e9cret-\u4e2d", "secret-token", "s\u00e9cret-\u4e2dX"],
    ids=["other-non-ascii", "prefix", "ascii", "longer"],
)
def test_a_non_ascii_configured_token_refuses_other_text(provided):
    assert internal_token_matches(provided, "s\u00e9cret-\u4e2d\u6587") is False


@pytest.mark.parametrize(
    ("provided", "configured"),
    [
        ("\ud800", "secret-token"),
        ("secret-token\udcff", "secret-token"),
        ("secret-token", "secret-token\udcff"),
        ("secret-token\udcff", "secret-token\udcff"),
    ],
    ids=["presented-alone", "presented-suffix", "configured", "both-the-same"],
)
def test_a_lone_surrogate_on_either_side_never_matches_and_never_raises(provided, configured):
    """A lone surrogate has no UTF-8 encoding. Decision: the value never matches, not
    even the same text configured (a token read from the environment through
    Python's `surrogateescape` holds one only when it is not valid UTF-8)."""
    assert internal_token_matches(provided, configured) is False
