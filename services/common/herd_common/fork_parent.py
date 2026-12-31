"""What reservations and cabling agree on about the version of a topology that a fork is
made from (RES-TOPO-9, TOPO-FORK-2)."""

# The `error` of the 409 that refuses a fork create whose `parent_version_id` names a version
# cabling does not store: no fork is made of another one. Reservations stores it as the
# reservation's refusal `topology_gone` (RES-FORK-21).
FORK_PARENT_VERSION_GONE_ERROR = "fork_parent_version_gone"
