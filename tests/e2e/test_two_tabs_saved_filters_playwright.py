"""Two browser sessions of one account change different saved filters of one list
(issue #2271, OPS-PREF-14), in a real browser, on each of the three list pages.

A tab reads the saved preferences once. Before the fix a filter change saved the
page's whole filter object as that tab held it, so the tab that had read earlier
erased what the other had saved since. Every check reads the stored preference
back through the API; the pages are asked what they show only after a reload,
since a change made in one tab is not shown in the other before that.

The preference is per-user server state shared with every other session of the
admin, so the test restores the baseline in a `finally`, after both pages were
refused any further write. It creates no device, reservation, or topology: the
saved search is a per-run token that matches nothing.
"""

import uuid
from typing import NamedTuple

import pytest
from playwright.sync_api import expect

from .conftest import (
    HOST_BASE_URL,
    pw_api,
    pw_login,
    pw_prefs_patch_carries,
    pw_refuse_preference_writes,
)

PREFS_PATH = "/user-profile/preferences"


class ListPage(NamedTuple):
    path: str
    # The page's key in `saved_filters`.
    key: str
    search_label: str
    # The filter the first tab changes: its label, saved field, the value picked,
    # and the value that clears it.
    select: tuple[str, str, str, str]


PAGES = [
    ListPage("/inventory", "inventory", "Search devices", ("Status", "status", "OFFLINE", "")),
    ListPage(
        "/reservations", "reservations", "Search reservations", ("Status", "status", "FAILED", "")
    ),
    ListPage("/topology", "topologies", "Search topologies", ("Owner", "owner", "mine", "all")),
]


def _stored(page, key: str) -> dict:
    resp = pw_api(page, "GET", PREFS_PATH)
    return resp.json()["saved_filters"].get(key) or {}


def _store(page, key: str, value: dict, **kwargs) -> None:
    pw_api(page, "PATCH", PREFS_PATH, json={"saved_filters": {key: value}}, **kwargs)


@pytest.mark.parametrize("target", PAGES, ids=lambda p: p.key)
def test_two_tabs_that_change_different_filters_keep_both(pw_contexts, target):
    label, field, picked, cleared = target.select
    token = f"e2e-2271-{uuid.uuid4().hex[:10]}"
    first, second = (pw_contexts.new(ignore_https_errors=True).new_page() for _ in range(2))
    pw_login(first)
    pw_login(second)
    baseline = _stored(first, target.key)

    def select_saved(page, value: str) -> None:
        """Pick `value` and wait for the answer to the PATCH that saves it."""
        saved = None if value == cleared else value
        with page.expect_response(
            lambda r: pw_prefs_patch_carries(r, target.key, saved, key=field)
        ) as info:
            page.get_by_label(label, exact=True).select_option(value)
        assert info.value.status == 200

    def search_saved(page, text: str) -> None:
        with page.expect_response(
            lambda r: pw_prefs_patch_carries(r, target.key, text, key="search")
        ) as info:
            page.get_by_label(target.search_label, exact=True).fill(text)
        assert info.value.status == 200

    try:
        _store(first, target.key, {"search": token})
        for page in (first, second):
            page.goto(f"{HOST_BASE_URL}{target.path}")
            # The saved search in the box: this tab has read the preferences.
            expect(page.get_by_label(target.search_label, exact=True)).to_have_value(token)

        # The issue's steps: the second tab does not know of the first one's change.
        select_saved(first, picked)
        assert _stored(first, target.key) == {"search": token, field: picked}
        search_saved(second, f"{token}-2")
        assert _stored(first, target.key) == {"search": f"{token}-2", field: picked}

        # A cleared filter is a change like another: the first tab still holds the
        # old search, and clearing its own filter leaves the newer one stored.
        select_saved(first, cleared)
        assert _stored(first, target.key) == {"search": f"{token}-2"}

        # Both tabs change one field: the later change stands.
        search_saved(first, f"{token}-3")
        search_saved(second, f"{token}-4")
        select_saved(first, picked)
        final = {"search": f"{token}-4", field: picked}
        assert _stored(first, target.key) == final

        # The next read shows each tab what the other saved.
        for page in (first, second):
            page.reload()
            expect(page.get_by_label(target.search_label, exact=True)).to_have_value(f"{token}-4")
            expect(page.get_by_label(label, exact=True)).to_have_value(picked)
        assert _stored(first, target.key) == final
    finally:
        # The restore below must be the last preference write: refuse the pages' own.
        pw_refuse_preference_writes(first)
        pw_refuse_preference_writes(second)
        _store(first, target.key, baseline, allow_errors=True)
        restored = _stored(first, target.key)
        if restored != baseline:
            pytest.fail(f"{target.key} preference not restored: {restored!r} != {baseline!r}")
