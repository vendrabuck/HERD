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
