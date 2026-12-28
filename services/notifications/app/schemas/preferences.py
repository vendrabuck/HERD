import logging

from herd_common.column_text import ColumnText
from pydantic import BaseModel, Field, ValidationError

logger = logging.getLogger(__name__)

DEFAULT_EVENT_TYPES = (
    "reservation.created",
    "reservation.updated",
    "reservation.cancelled",
    "reservation.completed",
    # ROADMAP #13 iter 2: device health-transition events fan out to admins
    # and active reservation holders. User toggle is fleet-wide; per-device
    # opt-out is a future iter.
    "device.health_transition",
    # ROADMAP #40: upcoming-expiry reminder, emitted by the reservations
    # expiration task within a configurable lead window of end_time.
    "reservation.expiring_soon",
    # Issue #1077: the owner hears when a reservation fails. Default on, and a
    # user whose stored preferences predate this key gets it on through
    # with_defaults (an absent key is filled in as True).
    "reservation.failed",
    # RES-FORK-23: the owner hears when an ACTIVE reservation's wiring was refused.
    # Default on, filled in by with_defaults for preferences stored before the key.
    "reservation.wiring_refused",
)

# Event types that have no preference of their own and follow another one's
# (RES-FORK-25): the message that a refusal cleared is governed by the owner's
# "Wiring not set up" choice, so a user who muted the refusal never hears the
# all-clear either. Never a key of DEFAULT_EVENT_TYPES, so Settings shows no toggle.
PREFERENCE_KEY_OF = {
    "reservation.wiring_unblocked": "reservation.wiring_refused",
}


def preference_key(event_type: str) -> str:
    """The `events` key that decides whether `event_type` is sent."""
    return PREFERENCE_KEY_OF.get(event_type, event_type)


class NotificationChannels(BaseModel):
    """Per-user channel opt-in.

    in_app defaults on (unchanged behavior). The outbound channels (email,
    chat, webhook) default off so a user hears nothing on a new channel until
    they explicitly opt in, per the issue's "outbound channels default off".
    """

    in_app: bool = True
    email: bool = False
    chat: bool = False
    webhook: bool = False


class NotificationPreferences(BaseModel):
    channels: NotificationChannels = Field(default_factory=NotificationChannels)
    events: dict[str, bool] = Field(default_factory=dict)

    def event_enabled(self, event_type: str) -> bool:
        return self.events.get(preference_key(event_type), True)

    def channel_enabled(self, channel: str) -> bool:
        return bool(getattr(self.channels, channel, True))

    @classmethod
    def with_defaults(cls, stored: dict | None) -> "NotificationPreferences":
        if stored is not None and not isinstance(stored, dict):
            logger.warning(
                "Ignoring non-dict stored notification preferences (%s); using defaults",
                type(stored).__name__,
            )
            stored = None
        try:
            prefs = cls.model_validate(dict(stored)) if stored else cls()
        except ValidationError:
            logger.warning("Ignoring malformed stored notification preferences; using defaults")
            prefs = cls()
        for event_type in DEFAULT_EVENT_TYPES:
            prefs.events.setdefault(event_type, True)
        return prefs


class NotificationPreferencesUpdate(BaseModel):
    channels: NotificationChannels | None = Field(
        default=None,
        description=(
            "Only the channels named here change. One left out keeps its stored value, not "
            "the default its schema shows."
        ),
    )
    # The keys are written to user-profile's `extras`, a jsonb column (issue #1764).
    events: dict[ColumnText, bool] | None = Field(
        default=None, description="Only the events named here change."
    )
