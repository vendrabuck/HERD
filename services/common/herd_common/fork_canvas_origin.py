"""What reservations and cabling agree on about the version a fork's canvas was made from
(issue #2387, TOPO-ORDER-4).

A Commit releases each line its canvas does not draw. So it names the version the person
saw, and cabling refuses it when somebody else changed what is wired since.
"""

import uuid

from pydantic import BaseModel, Field

# The most a version number's Integer column holds.
MAX_FORK_VERSION = 2_147_483_647

# The `error` of the 409 that refuses a save for a newer version. Nothing was stored.
FORK_VERSION_CHANGED_ERROR = "fork_version_changed"


class CanvasOrigin(BaseModel):
    """The version a canvas was made from, as the page that sends it knows it.

    `canvas_id` is a random id the page gives each canvas it reads from the server and keeps
    while that canvas is edited. A version saved under the same id is the person's own, also
    when the page never got the answer that says its number.

    Like a `WriteOrder` it names no person and grants nothing: whoever may save the fork may
    name any version, or none.
    """

    version: int = Field(strict=True, ge=1, le=MAX_FORK_VERSION)
    canvas_id: uuid.UUID | None = None
