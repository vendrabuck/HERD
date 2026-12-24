import pytest
from app.schemas.preferences import DEFAULT_EVENT_TYPES, NotificationPreferences, preference_key


def _assert_safe_defaults(prefs: NotificationPreferences) -> None:
    assert isinstance(prefs, NotificationPreferences)
    for event_type in DEFAULT_EVENT_TYPES:
        assert prefs.events.get(event_type) is True
    # Channel defaults: in_app on, outbound off.
    assert prefs.channels.in_app is True
    assert prefs.channels.email is False


class TestWithDefaults:
    def test_none_yields_defaults(self):
        _assert_safe_defaults(NotificationPreferences.with_defaults(None))

    def test_valid_dict_validated_and_filled(self):
        prefs = NotificationPreferences.with_defaults(
            {"channels": {"email": True}, "events": {"reservation.created": False}}
        )
        # Explicit value preserved.
        assert prefs.channels.email is True
        assert prefs.events["reservation.created"] is False
        # Unspecified event types still defaulted to True.
        for event_type in DEFAULT_EVENT_TYPES:
            if event_type != "reservation.created":
                assert prefs.events.get(event_type) is True

    def test_non_dict_string_falls_back(self):
        _assert_safe_defaults(NotificationPreferences.with_defaults("garbage"))

    def test_non_dict_list_falls_back(self):
        _assert_safe_defaults(NotificationPreferences.with_defaults([1, 2]))

    def test_non_dict_int_falls_back(self):
        _assert_safe_defaults(NotificationPreferences.with_defaults(123))

    def test_malformed_channels_falls_back(self):
        _assert_safe_defaults(NotificationPreferences.with_defaults({"channels": "not-a-dict"}))

    def test_malformed_events_falls_back(self):
        _assert_safe_defaults(NotificationPreferences.with_defaults({"events": "not-a-dict"}))


# Every event key that existed before issue #1077 added reservation.failed. A
# user who saved preferences then has exactly these keys stored, because a save
# stores the default of every switch not stored yet (INTEG-PREFS-4).
_PRE_1077_STORED = {
    "channels": {"in_app": True, "email": False, "chat": False, "webhook": False},
    "events": {
        "reservation.created": True,
        "reservation.updated": False,
        "reservation.cancelled": True,
        "reservation.completed": False,
        "device.health_transition": False,
        "reservation.expiring_soon": True,
    },
}


class TestReservationFailedDefault:
    """Issue #1077: reservation.failed is a default-on event key."""

    def test_failed_is_a_default_event_type(self):
        assert "reservation.failed" in DEFAULT_EVENT_TYPES

    def test_stored_preferences_predating_the_key_receive_it_on(self):
        prefs = NotificationPreferences.with_defaults(_PRE_1077_STORED)
        assert prefs.events["reservation.failed"] is True
        assert prefs.event_enabled("reservation.failed") is True
        # Every stored choice is kept exactly as it was.
        for key, value in _PRE_1077_STORED["events"].items():
            assert prefs.events[key] is value

    def test_explicit_opt_out_of_failed_is_kept(self):
        stored = {"events": {**_PRE_1077_STORED["events"], "reservation.failed": False}}
        prefs = NotificationPreferences.with_defaults(stored)
        assert prefs.events["reservation.failed"] is False
        assert prefs.event_enabled("reservation.failed") is False

    def test_with_defaults_does_not_mutate_the_stored_dict(self):
        stored = {"events": dict(_PRE_1077_STORED["events"])}
        NotificationPreferences.with_defaults(stored)
        assert "reservation.failed" not in stored["events"]


class TestWiringRefusedDefault:
    """RES-FORK-23: reservation.wiring_refused is a default-on event key."""

    def test_wiring_refused_is_a_default_event_type(self):
        assert "reservation.wiring_refused" in DEFAULT_EVENT_TYPES

    def test_stored_preferences_predating_the_wiring_key_receive_it_on(self):
        stored = {"events": {**_PRE_1077_STORED["events"], "reservation.failed": False}}
        prefs = NotificationPreferences.with_defaults(stored)
        assert prefs.events["reservation.wiring_refused"] is True
        assert prefs.event_enabled("reservation.wiring_refused") is True
        for key, value in stored["events"].items():
            assert prefs.events[key] is value

    def test_explicit_opt_out_of_wiring_refused_is_kept(self):
        prefs = NotificationPreferences.with_defaults(
            {"events": {"reservation.wiring_refused": False}}
        )
        assert prefs.event_enabled("reservation.wiring_refused") is False


class TestWiringUnblockedFollowsTheRefusal:
    """RES-FORK-25, INTEG-PREFS-11: reservation.wiring_unblocked has no toggle of its
    own; the owner's reservation.wiring_refused choice decides it, in both directions."""

    @pytest.mark.parametrize("choice", [True, False])
    def test_the_refusal_choice_decides_the_all_clear(self, choice):
        prefs = NotificationPreferences.with_defaults(
            {"events": {"reservation.wiring_refused": choice}}
        )
        assert prefs.event_enabled("reservation.wiring_unblocked") is choice

    def test_a_stored_key_of_its_own_is_never_read(self):
        prefs = NotificationPreferences.with_defaults(
            {
                "events": {
                    "reservation.wiring_refused": False,
                    "reservation.wiring_unblocked": True,
                }
            }
        )
        assert prefs.event_enabled("reservation.wiring_unblocked") is False

    def test_it_is_on_by_default_and_has_no_settings_key(self):
        prefs = NotificationPreferences.with_defaults(None)
        assert prefs.event_enabled("reservation.wiring_unblocked") is True
        assert "reservation.wiring_unblocked" not in DEFAULT_EVENT_TYPES
        assert "reservation.wiring_unblocked" not in prefs.events

    def test_every_other_event_keeps_its_own_key(self):
        prefs = NotificationPreferences.with_defaults(
            {"events": {"reservation.wiring_refused": False}}
        )
        for event_type in DEFAULT_EVENT_TYPES:
            if event_type != "reservation.wiring_refused":
                assert prefs.event_enabled(event_type) is True
        assert preference_key("reservation.created") == "reservation.created"
        assert preference_key("reservation.wiring_unblocked") == "reservation.wiring_refused"
