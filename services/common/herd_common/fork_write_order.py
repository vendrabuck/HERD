"""What reservations and cabling agree on about a canvas written to a fork (issues #2425
and #2426; TOPO-ORDER-1 and TOPO-ORDER-2): the order the page gives its canvases, and the
two refusals.

A `WriteOrder` orders writes and does nothing else. It names no person, and no permission
is read from it: whoever may write the fork may send any order, and it can only decide
which of the canvases sent under the same session id stays.
"""

import uuid

from pydantic import BaseModel, Field

# The most a mark's Integer column holds.
MAX_CANVAS_NUMBER = 2_147_483_647

# The `error` of the two 409 answers that say a canvas was not stored for its order or its
# time. Reservations answers the second one as a 503: the caller may send it again.
FORK_CANVAS_SUPERSEDED_ERROR = "fork_canvas_superseded"
FORK_WRITE_EXPIRED_ERROR = "fork_write_expired"


class WriteOrder(BaseModel):
    """Which canvas of which page session a write carries.

    `session_id` is a random id one page load gives itself. `number` goes up with each
    new canvas that page sends, and two writes of the same canvas carry the same one.
    """

    session_id: uuid.UUID
    number: int = Field(strict=True, ge=1, le=MAX_CANVAS_NUMBER)
