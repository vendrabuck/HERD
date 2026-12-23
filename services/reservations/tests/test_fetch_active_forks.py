"""Unit tests for `_fetch_active_forks` (issue #571 item 3).

`_fetch_active_forks` is the single paginated read the standing reconciler makes
per tick (ADR 0006 Decision 5 / ADR 0007 Decision 2). Its happy path has live
nightly coverage via tests/integration/test_reservation_fork_flow.py, but three
branches never run anywhere below 200 active forks: the multi-page continuation,
the raise_for_status failure, and the no-token early return. Exercised here
against httpx.MockTransport so no real network is used.
"""

from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from app.services.reservation_service import _fetch_active_forks
from herd_common.upstream_body import UpstreamBodyUnusable

_ABSENT = object()


def _forks_page(entries: list[tuple[UUID, int]], total: object) -> dict:
    body: dict = {
        "forks": [
            {"reservation_id": str(rid), "latest_fork_version": version} for rid, version in entries
        ]
    }
    if total is not _ABSENT:
        body["total"] = total
    return body


async def _walk(pages: list[list[tuple[UUID, int]]], total: object) -> tuple[list, list[int]]:
    """Serve `pages` by `skip` (an empty page past the last) with `total` on each,
    and return what `_fetch_active_forks` read and the skips it asked for."""
    skips: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        skip = int(request.url.params["skip"])
        limit = int(request.url.params["limit"])
        skips.append(skip)
        index = skip // limit
        entries = pages[index] if index < len(pages) else []
        return httpx.Response(200, json=_forks_page(entries, total))

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch(
            "app.services.reservation_service.httpx.AsyncClient",
            return_value=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ),
    ):
        mock_settings.internal_api_token = "tok"
        mock_settings.cabling_service_url = "http://cabling"
        result = await _fetch_active_forks()
    return result, skips


@pytest.mark.asyncio
async def test_fetch_active_forks_pages_through_multiple_pages():
    """Two full pages (limit=200 each) plus a short final page: all combined,
    and the loop terminates once skip reaches total."""
    page1 = [(uuid4(), 1) for _ in range(200)]
    page2 = [(uuid4(), 2) for _ in range(200)]
    page3 = [(uuid4(), 3) for _ in range(37)]
    total = len(page1) + len(page2) + len(page3)
    pages = [page1, page2, page3]
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        skip = int(request.url.params["skip"])
        limit = int(request.url.params["limit"])
        calls.append({"skip": skip, "limit": limit})
        index = skip // limit
        entries = pages[index]
        return httpx.Response(200, json=_forks_page(entries, total))

    transport = httpx.MockTransport(handler)

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch(
            "app.services.reservation_service.httpx.AsyncClient",
            return_value=httpx.AsyncClient(transport=transport),
        ),
    ):
        mock_settings.internal_api_token = "tok"
        mock_settings.cabling_service_url = "http://cabling"
        result = await _fetch_active_forks()

    expected = [(rid, v) for rid, v in page1 + page2 + page3]
    assert result == expected
    # Exactly three page fetches: skip=0, 200, 400 (the third page's skip(600)
    # >= total(437) stops the loop after that page is read, no fourth call).
    assert [c["skip"] for c in calls] == [0, 200, 400]


@pytest.mark.asyncio
async def test_fetch_active_forks_stops_on_short_page_even_if_total_claims_more():
    """A page shorter than `limit` stops the walk immediately (issue #710), even
    when the server's `total` claims more rows remain. The set the sweep is
    walking is live (a concurrent save or archive can change it mid-walk), so a
    short page is definitive proof no more rows exist and is cheaper and more
    robust than trusting `total` to stay consistent across pages.
    """
    only_page = [(uuid4(), 1) for _ in range(5)]  # far short of limit=200
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        skip = int(request.url.params["skip"])
        limit = int(request.url.params["limit"])
        calls.append({"skip": skip, "limit": limit})
        # A stale/inconsistent total that would otherwise imply another page.
        return httpx.Response(200, json=_forks_page(only_page, total=999))

    transport = httpx.MockTransport(handler)

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch(
            "app.services.reservation_service.httpx.AsyncClient",
            return_value=httpx.AsyncClient(transport=transport),
        ),
    ):
        mock_settings.internal_api_token = "tok"
        mock_settings.cabling_service_url = "http://cabling"
        result = await _fetch_active_forks()

    expected = [(rid, v) for rid, v in only_page]
    assert result == expected
    # Exactly one fetch: the short page (5 rows on a 200 limit) stops the walk
    # even though total=999 would otherwise imply skip=200 is still < total.
    assert [c["skip"] for c in calls] == [0]


@pytest.mark.asyncio
async def test_fetch_active_forks_error_status_raises():
    """A non-2xx status raises via raise_for_status rather than returning partial data."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    transport = httpx.MockTransport(handler)

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch(
            "app.services.reservation_service.httpx.AsyncClient",
            return_value=httpx.AsyncClient(transport=transport),
        ),
    ):
        mock_settings.internal_api_token = "tok"
        mock_settings.cabling_service_url = "http://cabling"
        with pytest.raises(httpx.HTTPStatusError):
            await _fetch_active_forks()


@pytest.mark.asyncio
async def test_fetch_active_forks_no_token_returns_empty_with_no_http_call():
    """An unset internal_api_token short-circuits to [] before any HTTP call is made."""
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json=_forks_page([], 0))

    transport = httpx.MockTransport(handler)

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch(
            "app.services.reservation_service.httpx.AsyncClient",
            return_value=httpx.AsyncClient(transport=transport),
        ),
    ):
        mock_settings.internal_api_token = ""
        mock_settings.cabling_service_url = "http://cabling"
        result = await _fetch_active_forks()

    assert result == []
    assert called is False


@pytest.mark.asyncio
async def test_an_absent_total_pages_until_a_short_page():
    """Issue #1977: with no `total`, only a short page ends the walk. Two full pages
    and a short third are all read; the absent `total` no longer stands in as the
    count read so far, which ended the walk after the first full page."""
    pages = [[(uuid4(), 1) for _ in range(200)], [(uuid4(), 2) for _ in range(200)]]
    pages.append([(uuid4(), 3) for _ in range(7)])
    result, skips = await _walk(pages, _ABSENT)
    assert result == pages[0] + pages[1] + pages[2]
    assert skips == [0, 200, 400]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "total", [-1, True, False, None], ids=["minus-one", "true", "false", "null"]
)
async def test_a_full_page_with_a_total_that_is_not_a_count_is_refused(total):
    """Issue #1977: a full first page whose `total` is not a non-negative JSON integer
    raises the unusable-answer type after that one request (the caller skips the
    tick's fork reconcile, RES-FORK-15); it never returns the first page as the whole
    ACTIVE set."""
    pages = [[(uuid4(), 1) for _ in range(200)], [(uuid4(), 2) for _ in range(5)]]
    with pytest.raises(UpstreamBodyUnusable) as exc:
        await _walk(pages, total)
    assert exc.value.reason == "wrong_field"


@pytest.mark.asyncio
async def test_a_total_of_zero_or_the_count_ends_the_walk_after_a_full_page():
    """The control: an integer `total` the walk has reached ends it after a full
    page, with no request for the next one (issue #710's stop on `total`)."""
    pages = [[(uuid4(), 1) for _ in range(200)], [(uuid4(), 2) for _ in range(5)]]
    for total in (0, 200):
        result, skips = await _walk(pages, total)
        assert result == pages[0]
        assert skips == [0]


# --- issue #1991: the walk asks for at most LIST_WALK_MAX_PAGES pages ---

# The bound RES-FORK-15 states, written out here rather than imported, so a change of
# the shared constant fails these tests instead of moving them with it.
BOUND = 200
LIMIT = 200


class _PeerHardStop(BaseException):
    """Raised by the fake cabling on a request past the bound. Not an Exception, so
    nothing in the walk catches it: a walk without its bound fails at once, never
    spins."""


def _rows(page: int, count: int = LIMIT) -> list[tuple[UUID, int]]:
    return [(UUID(int=page * LIMIT + i + 1), page + 1) for i in range(count)]


async def _bounded_walk(page_rows, total: object) -> tuple[object, list[int]]:
    """Serve page `n` (the n-th request, counted from 0) as `page_rows(n, skip)` with
    `total` on each, and raise _PeerHardStop on request BOUND + 1. Returns what the walk
    returned (or the exception it raised) and the skips it asked for."""
    skips: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        skip = int(request.url.params["skip"])
        assert int(request.url.params["limit"]) == LIMIT
        skips.append(skip)
        if len(skips) > BOUND:
            raise _PeerHardStop(f"request {len(skips)} for the active forks")
        return httpx.Response(200, json=_forks_page(page_rows(len(skips) - 1, skip), total))

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch(
            "app.services.reservation_service.httpx.AsyncClient",
            return_value=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ),
    ):
        mock_settings.internal_api_token = "tok"
        mock_settings.cabling_service_url = "http://cabling"
        try:
            outcome: object = await _fetch_active_forks()
        except UpstreamBodyUnusable as exc:
            outcome = exc
    return outcome, skips


def _ignores_skip(page: int, skip: int) -> list[tuple[UUID, int]]:
    return _rows(0)


def _never_ends(page: int, skip: int) -> list[tuple[UUID, int]]:
    """A full page of forks not listed before, on every request."""
    return _rows(page)


def _honest(full_pages: int, last: int = 0):
    """A cabling holding `full_pages` full pages and then `last` rows, served by skip."""

    def page_rows(page: int, skip: int) -> list[tuple[UUID, int]]:
        index = skip // LIMIT
        if index < full_pages:
            return _rows(index)
        return _rows(index, last) if index == full_pages else []

    return page_rows


UNENDED_PEERS = {
    "never-ends-no-total": (_never_ends, _ABSENT),
    "never-ends-huge-total": (_never_ends, 10**9),
    "honest-pages-total-past-the-bound": (_honest(BOUND + 5), BOUND * LIMIT + 1),
    "honest-pages-no-total-past-the-bound": (_honest(BOUND + 5), _ABSENT),
    "one-page-over-the-bound": (_honest(BOUND, 1), BOUND * LIMIT + 1),
    "bound-full-pages-no-total": (_honest(BOUND), _ABSENT),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("page_rows", "total"), UNENDED_PEERS.values(), ids=UNENDED_PEERS.keys())
async def test_a_listing_that_does_not_end_within_the_bound_is_unusable(page_rows, total):
    """RES-FORK-15 (issue #1991): a cabling whose listing has not ended after BOUND
    pages (it keeps answering full pages of forks not listed before with no `total`, or a
    `total` past what BOUND pages hold) gets exactly BOUND requests, at skips 0 to
    39,800, and the walk raises the unusable-answer type with `list_unended`; it never
    returns the 40,000 rows read as the whole ACTIVE set. With the bound removed the
    fake's request BOUND + 1 raises _PeerHardStop and the test fails at once. The last
    case cannot tell 40,000 forks from more without a 201st request, so it refuses
    too: an honest cabling always sends `total`, which ends that walk (next test)."""
    outcome, skips = await _bounded_walk(page_rows, total)
    assert isinstance(outcome, UpstreamBodyUnusable)
    assert outcome.reason == "list_unended"
    assert skips == [page * LIMIT for page in range(BOUND)]


ENDED_LISTINGS = {
    "one-page-under-the-bound-by-total": (_honest(BOUND - 1), (BOUND - 1) * LIMIT, BOUND - 1),
    "one-page-under-the-bound-short-page": (_honest(BOUND - 2, 3), _ABSENT, BOUND - 1),
    "exactly-the-bound-by-total": (_honest(BOUND), BOUND * LIMIT, BOUND),
    "exactly-the-bound-short-last-page": (_honest(BOUND - 1, LIMIT - 1), _ABSENT, BOUND),
    "exactly-the-bound-empty-last-page": (_honest(BOUND - 1), _ABSENT, BOUND),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page_rows", "total", "requests"), ENDED_LISTINGS.values(), ids=ENDED_LISTINGS.keys()
)
async def test_a_listing_that_ends_within_the_bound_is_returned_whole(page_rows, total, requests):
    """The control (issue #1991): a listing that ends on or before page BOUND, by a
    short or empty page or by reaching `total`, is returned whole after exactly the
    requests it needs, the last of them the BOUND-th at most. A bound one page too
    small refuses the BOUND-th-page cases."""
    outcome, skips = await _bounded_walk(page_rows, total)
    assert not isinstance(outcome, UpstreamBodyUnusable), outcome
    expected: list[tuple[UUID, int]] = []
    for page in range(requests):
        expected += page_rows(page, page * LIMIT)
    assert outcome == expected
    assert skips == [page * LIMIT for page in range(requests)]


@pytest.mark.asyncio
@pytest.mark.parametrize("total", ["40000", 40000.0], ids=["string", "with-a-fraction"])
async def test_a_total_of_the_wrong_type_is_refused_on_the_first_page(total):
    """A peer that ignores `skip` and sends a `total` of the wrong JSON type is refused
    after its first page (issue #1977's `wrong_field`), well inside the bound."""
    outcome, skips = await _bounded_walk(_ignores_skip, total)
    assert isinstance(outcome, UpstreamBodyUnusable)
    assert outcome.reason == "wrong_field"
    assert skips == [0]


@pytest.mark.asyncio
async def test_the_walk_takes_its_bound_from_the_shared_constant(monkeypatch):
    """Issue #1991: the listing's bound is herd_common's `LIST_WALK_MAX_PAGES`, the
    one place it is set. With it set to 3, an endless cabling gets exactly 3 requests
    and the walk raises `list_unended`; a bound of the site's own (a local
    `range(200)`) makes request 4, where this fake stops hard."""
    from herd_common import upstream_body

    monkeypatch.setattr(upstream_body, "LIST_WALK_MAX_PAGES", 3)
    skips: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        skips.append(int(request.url.params["skip"]))
        if len(skips) > 3:
            raise _PeerHardStop(f"request {len(skips)} past the shared bound of 3")
        return httpx.Response(200, json=_forks_page(_rows(len(skips) - 1), _ABSENT))

    with (
        patch("app.services.reservation_service.settings") as mock_settings,
        patch(
            "app.services.reservation_service.httpx.AsyncClient",
            return_value=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ),
    ):
        mock_settings.internal_api_token = "tok"
        mock_settings.cabling_service_url = "http://cabling"
        with pytest.raises(UpstreamBodyUnusable) as exc:
            await _fetch_active_forks()
    assert exc.value.reason == "list_unended"
    assert skips == [0, 200, 400]


# --- issue #2021: the walk counts distinct forks, and a repeated fork is unusable ---


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [2 * LIMIT, 10**9, _ABSENT], ids=["two-pages", "huge", "absent"])
async def test_a_cabling_that_repeats_its_first_page_is_unusable(total):
    """RES-FORK-15: a cabling that ignores `skip` and answers page 1 again, with a
    `total` of two pages, used to end the walk with page 1 twice and page 2 never read.
    Now the second request's page raises `list_repeated`, whatever the `total` says."""
    outcome, skips = await _bounded_walk(_ignores_skip, total)
    assert isinstance(outcome, UpstreamBodyUnusable), outcome
    assert outcome.reason == "list_repeated"
    assert skips == [0, LIMIT]


@pytest.mark.asyncio
async def test_one_repeated_fork_on_a_short_last_page_is_unusable():
    """A single repeat is enough, on the page that would end the walk too: the row it
    pushed off is not in the answer, so the set is not cabling's."""

    def page_rows(page: int, skip: int) -> list[tuple[UUID, int]]:
        return _rows(0) if page == 0 else [_rows(1, 1)[0], _rows(0)[-1]]

    outcome, skips = await _bounded_walk(page_rows, _ABSENT)
    assert isinstance(outcome, UpstreamBodyUnusable), outcome
    assert outcome.reason == "list_repeated"
    assert skips == [0, LIMIT]


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [2 * LIMIT, _ABSENT], ids=["by-total", "by-short-page"])
async def test_an_honest_two_page_listing_is_returned_whole(total):
    """The control: two pages of distinct forks are returned in cabling's order."""
    outcome, _skips = await _bounded_walk(_honest(2), total)
    assert outcome == _rows(0) + _rows(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [2 * LIMIT, _ABSENT], ids=["total", "no-total"])
async def test_a_page_without_a_forks_list_is_unusable_and_an_empty_one_ends_the_walk(total):
    """RES-FORK-15: page 2 of a listing whose page 1 was full. With no `forks` key, or a
    `forks` that is not a list, the page is unusable (`wrong_field`); it used to read as
    empty when the key was missing, and page 1's forks were taken as the whole ACTIVE
    set. An honest empty page, `"forks": []`, still ends the walk."""

    async def walk(second_page: dict) -> object:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.params["skip"] == "0":
                return httpx.Response(200, json=_forks_page(_rows(0), total))
            body = second_page if total is _ABSENT else {**second_page, "total": total}
            return httpx.Response(200, json=body)

        with (
            patch("app.services.reservation_service.settings") as mock_settings,
            patch(
                "app.services.reservation_service.httpx.AsyncClient",
                return_value=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            ),
        ):
            mock_settings.internal_api_token = "tok"
            mock_settings.cabling_service_url = "http://cabling"
            try:
                return await _fetch_active_forks()
            except UpstreamBodyUnusable as exc:
                return exc.reason

    for unusable in ({}, {"forks": None}, {"forks": {}}, {"reservation_ids": []}):
        assert await walk(unusable) == "wrong_field", unusable
    assert await walk({"forks": []}) == _rows(0)
