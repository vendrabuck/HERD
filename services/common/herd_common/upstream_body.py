"""The ONE guarded read of a JSON body another HERD service answered (issue #1577).

A caller that has an `httpx.Response` from a sibling service and needs its JSON
body calls `read_json_body(resp, expect=...)` instead of `resp.json()`. The
helper turns every body it cannot hand back as the expected top-level type into
ONE exception, `UpstreamBodyUnusable`, whose `reason` is a fixed code:

- `not_json`: the body is not JSON or not UTF-8 (`json.JSONDecodeError` and
  `UnicodeDecodeError`, both `ValueError`), holds an integer longer than
  Python's digit limit (also a `ValueError`), holds `NaN`, `Infinity`, or
  `-Infinity` (not JSON; Python's decoder accepts them unless told not to) or a
  number literal that overflows to infinity (`1e400`), or
  holds a string or key with a lone surrogate (an escape such as `"\\ud800"`
  decodes to one). The last two parse but cannot be rendered again: a relay
  that passed one on would fail in its own response. No HERD service can send
  either, since every JSON response is rendered with `allow_nan=False` and
  encoded as UTF-8.
- `too_deep`: the body is nested deeper than the decoder's recursion limit
  (`RecursionError`, which is a `RuntimeError`, not a `ValueError`, so a catch
  of `ValueError` alone misses it). The depth at which the decoder raises
  differs between interpreters (#1487, #1538); the helper does not depend on it.
- `wrong_type`: the body parsed, but its top-level value is not an instance of
  `expect` (a list, a string, a number, a boolean, or JSON `null` where an
  object is expected, and so on).

`read_json_body` itself raises only those three; `wrong_field` and
`list_unended` are raised by callers, as below.

A caller that checks the fields it needs raises the same exception with
`wrong_field` for a missing or wrongly typed field, so each site maps one type
to its documented failure path (a fixed 503, a closed or open answer, a
skipped and logged row). A paging loop that reaches `LIST_WALK_MAX_PAGES`
pages before the list ended raises it with `list_unended` (issue #1991; see
`list_walk_pages`).

The exception never carries body text: its message is the fixed reason, and it
is raised outside the decoder's `except` block, so neither `__cause__` nor
`__context__` holds the decoder's exception (whose `doc` attribute is the whole
body). Log it by `reason` or class name; never put the body, `resp.text`, or a
decoder message in a row, a response, or a log line.
"""

from __future__ import annotations

import math
import uuid
from typing import Any

from herd_common.validation_errors import holds_lone_surrogate

NOT_JSON = "not_json"
TOO_DEEP = "too_deep"
WRONG_TYPE = "wrong_type"
WRONG_FIELD = "wrong_field"
LIST_UNENDED = "list_unended"

REASONS = frozenset({NOT_JSON, TOO_DEEP, WRONG_TYPE, WRONG_FIELD, LIST_UNENDED})

# The most pages one walk over another HERD service's list may request (issue
# #1991). Every such walk loops over `list_walk_pages()`, so this is the one bound.
# Sized from the walks it covers: cabling's active forks at 200 a page is 40,000
# forks, and inventory's devices and auth's groups at 500 a page are 100,000 each,
# against a seeded demo of 1,000 devices (two pages of devices) and a handful of
# groups. The fleet report held the same 100,000-device cap before this constant
# (OPS-REPORT-10), and the frontend's `LIST_MAX_PAGES` is the same 200.
LIST_WALK_MAX_PAGES = 200


class UpstreamBodyUnusable(Exception):
    """A sibling service answered a body its caller cannot use.

    `reason` is one of `REASONS`; the message is fixed text built from it, so
    `str(exc)` never holds anything the upstream sent.
    """

    def __init__(self, reason: str) -> None:
        if reason not in REASONS:
            raise ValueError(f"unknown reason {reason!r}")
        super().__init__(f"upstream body unusable: {reason}")
        self.reason = reason


def read_json_body(resp: Any, *, expect: type | tuple[type, ...]) -> Any:
    """Parse `resp`'s JSON body and return it when it is an instance of `expect`.

    `expect` is the top-level type the caller needs: `dict` for an object,
    `list` for an array, or `object` to take any JSON value. Raises
    `UpstreamBodyUnusable` with `not_json`, `too_deep`, or `wrong_type`
    otherwise. The body is parsed through `resp.json(parse_constant=...)`, so a
    response stub whose `json` takes keyword arguments works the same as a real
    `httpx.Response`.
    """
    reason: str | None = None
    try:
        body = resp.json(parse_constant=_refuse_constant, parse_float=_finite_float)
    except ValueError:
        reason = NOT_JSON
    except RecursionError:
        reason = TOO_DEEP
    # Raised here, outside the except blocks, so the decoder's exception (which
    # carries the body as its `doc`) is neither the cause nor the context.
    if reason is not None:
        raise UpstreamBodyUnusable(reason)
    if holds_lone_surrogate(body):
        raise UpstreamBodyUnusable(NOT_JSON)
    if not isinstance(body, expect):
        raise UpstreamBodyUnusable(WRONG_TYPE)
    return body


def is_page_total(value: object) -> bool:
    """True when `value` can be a list page's `total`: a JSON integer (an int that
    is not a bool; JSON `true` and `false` load as bools, which Python counts as 1
    and 0) that is not negative.

    A paging loop stops on a `total` only when this holds (issue #1977): a boolean,
    a negative number, a float, a string, or `null` would otherwise end the walk
    after the first full page and hand back a partial list as the whole one. What a
    caller does with any other value (treat the page as unusable, or ignore the
    field and page until a short page) is the caller's documented choice."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def is_uuid_text(value: object) -> bool:
    """True when `value` is a JSON string holding a UUID in its canonical form, 32
    lower-case hex digits with four dashes: THE test of an id field of a peer's answer
    (issue #2032). Anything but a string is refused before it is parsed: `str()` of a JSON
    integer of 32 digits would read as a UUID. Every other spelling `uuid.UUID` reads
    (upper case, braces, `urn:uuid:`, no dashes) is refused too, because callers compare
    ids as text, and every HERD service sends the canonical form."""
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def list_walk_pages() -> range:
    """The page indexes one walk over another service's list may request: 0 up to
    `LIST_WALK_MAX_PAGES` (read when called), never more (issue #1991).

    A walk loops `for _ in list_walk_pages():`, leaves the loop (`break` or
    `return`) when the list ended, and takes its failure path in the loop's `else`,
    which runs only when the last allowed page did not end the list. A peer that
    ignores `skip`, or keeps answering full pages with no `total` that ends the walk,
    then costs at most `LIST_WALK_MAX_PAGES` requests, and the rows read so far are
    never handed back as the whole list."""
    return range(LIST_WALK_MAX_PAGES)


def _refuse_constant(name: str) -> Any:
    """`json.loads`'s hook for `NaN`, `Infinity`, and `-Infinity`, which are not
    JSON: a ValueError, so such a body is `not_json`. The name is not quoted."""
    raise ValueError("non-finite constant")


def _finite_float(text: str) -> float:
    """`json.loads`'s hook for a number with a fraction or an exponent: a literal
    such as `1e400` reads as infinity, which no response can render again, so it is
    a ValueError (`not_json`) like `Infinity` itself."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value
