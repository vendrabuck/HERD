"""Two browser sessions of one account each change one notification switch (issue #2385,
INTEG-UI-5, INTEG-PREFS-5), in a real browser.

In the first test both open the Settings page before either saves. Before the fix a save
wrote every switch as the page had read it, so the second save put the first one's switch
back. In the second, one tab holds an unsaved change that the other tab stores and then
takes back. Every check reads the stored preferences back through the API; what a page shows
after its save is asked of the page, since a save shows what is stored, the other session's
change included.

The preferences are per-user server state shared with every other session of the admin,
so each test puts the baseline back in a `finally`. Neither creates a device, reservation,
or topology.
"""

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login

PREFS_PATH = "/notifications/notifications/preferences"
LABELS = {
    ("channels", "email"): "Email",
    ("channels", "chat"): "Chat",
    ("events", "reservation.completed"): "Reservation completed",
    ("events", "reservation.created"): "Reservation confirmed",
}


def _stored(page) -> dict:
    return pw_api(page, "GET", PREFS_PATH).json()


def _restore(page, baseline: dict) -> None:
    pw_api(page, "PUT", PREFS_PATH, json=baseline, allow_errors=True)
    restored = _stored(page)
    if restored != baseline:
        pytest.fail(f"notification preferences not restored: {restored!r} != {baseline!r}")


def _box(page, switch):
    return page.get_by_label(LABELS[switch], exact=True)


def _save(page) -> dict:
    """Click Save, wait for its answer, and return what the page sent."""
    with page.expect_response(
        lambda r: r.request.method == "PUT" and r.url.endswith(PREFS_PATH)
    ) as info:
        page.get_by_role("button", name="Save", exact=True).click()
    assert info.value.status == 200
    return info.value.request.post_data_json


@pytest.mark.parametrize(
    ("first_switch", "second_switch"),
    [
        (("channels", "email"), ("events", "reservation.created")),
        (("events", "reservation.completed"), ("channels", "chat")),
        (("channels", "email"), ("channels", "chat")),
        (("events", "reservation.completed"), ("events", "reservation.created")),
    ],
    ids=["channel-then-event", "event-then-channel", "two-channels", "two-events"],
)
def test_two_tabs_that_change_different_switches_keep_both(
    pw_contexts, first_switch, second_switch
):
    first, second = (pw_contexts.new(ignore_https_errors=True).new_page() for _ in range(2))
    pw_login(first)
    pw_login(second)
    baseline = _stored(first)
    try:
        wanted = {group: dict(baseline[group]) for group in ("channels", "events")}
        for page in (first, second):
            page.goto(f"{HOST_BASE_URL}/settings")
            for group, name in (first_switch, second_switch):
                expect(_box(page, (group, name))).to_be_checked(checked=baseline[group][name])

        for page, switch in ((first, first_switch), (second, second_switch)):
            group, name = switch
            wanted[group][name] = not baseline[group][name]
            _box(page, switch).set_checked(wanted[group][name])
            sent = _save(page)
            assert _stored(first) == wanted
            # The page names its own change and no other switch.
            assert sent == {"channels": {}, "events": {}} | {group: {name: wanted[group][name]}}

        # The second page now shows the first one's switch as it is stored.
        group, name = first_switch
        expect(_box(second, first_switch)).to_be_checked(checked=wanted[group][name])
    finally:
        _restore(first, baseline)


def _come_back_to(page) -> None:
    """The tab comes to the front after more than the 30 seconds an answer stays fresh,
    so the page reads the settings again. The page's clock is moved, nothing waits."""
    page.clock.fast_forward(31_000)
    with page.expect_response(
        lambda r: r.request.method == "GET" and r.url.endswith(PREFS_PATH)
    ) as info:
        page.evaluate("window.dispatchEvent(new Event('visibilitychange'))")
    assert info.value.status == 200


def test_a_change_the_page_showed_as_stored_is_not_sent_when_another_tab_undoes_it(pw_contexts):
    context = pw_contexts.new(ignore_https_errors=True)
    first, second = context.new_page(), context.new_page()
    first.clock.install()
    pw_login(first)
    baseline = _stored(first)
    email, chat = ("channels", "email"), ("channels", "chat")
    was, chat_was = baseline["channels"]["email"], baseline["channels"]["chat"]
    try:
        for page in (first, second):
            page.goto(f"{HOST_BASE_URL}/settings")
            expect(_box(page, email)).to_be_checked(checked=was)
        _box(first, email).set_checked(not was)  # changed here, and not saved

        # The other tab stores the same choice, and this page reads it.
        _box(second, email).set_checked(not was)
        _save(second)
        _come_back_to(first)
        expect(_box(first, email)).to_be_checked(checked=not was)

        # The other tab takes it back, and this page reads that too.
        _box(second, email).set_checked(was)
        _save(second)
        _come_back_to(first)
        expect(_box(first, email)).to_be_checked(checked=was)

        _box(first, chat).set_checked(not chat_was)
        assert _save(first) == {"channels": {"chat": not chat_was}, "events": {}}
        assert _stored(first)["channels"] == baseline["channels"] | {"chat": not chat_was}
    finally:
        _restore(first, baseline)
