"""What reservations and cabling agree on about the number of a reservation's device set
(RES-FORK-28, TOPO-ORDER-3).

Reservations raises the number with every change of the set, so a number names one set.
Every call that depends on the set carries its number, and cabling takes none lower than
the highest it was told.
"""

# The `error` of the 409 that refuses a number. `number` beside it is the highest one told.
# Reservations reads the set again and sends the call again; when it gives up, it answers a
# 503 with the same `error`: nothing was stored, and the caller may ask again.
FORK_DEVICE_SET_CHANGED_ERROR = "fork_device_set_changed"

# The most either service's Integer column holds.
MAX_DEVICE_SET_NUMBER = 2_147_483_647
