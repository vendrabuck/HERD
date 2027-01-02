"""Fork-on-activation: deep-copy a parent topology into an editable per-reservation
fork plus snapshot its relevant physical wiring (issue #25, Phase 2).

See docs/design/0001-editable-reservation-topologies.md (Decision 2 contract #1,
Decision 3 pin, and open risk #1 on snapshot scope).

The connection-snapshot scope follows the design's recommended rule (open risk #1):
seed fork_connections from the parent canvas EDGES resolved to physical paths, NOT
the whole global connection graph. For each committed (non-proposal) canvas edge
between two resolvable devices, path choice (``resolve_canvas_wiring`` with the new
fork's ``ForkPathContext``, ADR 0019 phase 1) picks one shortest path and records each
physical hop as an L1 fork_connection carrying its backing physical connection id.
Edges with no path are skipped (the booking is already gated on connectivity by
validate/internal at create time); they leave no wire, exactly as an unreachable
physical route would. A link left with no path only because every path needs a Layer 1
cable another device pair of the canvas already takes (BB-PATH-3) is skipped the same
way, and the activation logs one warning naming the fork and those edge ids.

Issue #721 (ADR 0006 amendment, 2026-09-04 review sweep): the snapshot above used to
write fork_connections with no cross-reservation port-claim check at all, so two
reservations forking the same topology (or two topologies sharing a trunk) could both
materialize the same physical hops with nothing to object, an invariant violation
reachable with zero concurrency. ``create_fork`` now runs the same
``lock_port_claims``/``assert_no_port_claims`` pair ``save_fork`` runs, before any
fork_connections row is written, sharing both helpers with ``fork_save_service``.

ADR 0014 phase 1 (issue #34), R4 review fix on 2ade362c: activation does NOT gate on
L3 routing intent. ``create_fork`` used to run ``gate_l3_intent`` (422 on a malformed
shape, 409 on a failed validation pass) exactly like ``save_fork``; that made a
reservation's create-time topology judgment revocable by drift between create and
activation (a topology edit, or the config-version fetch answering differently), which
could strand an otherwise-provisioned reservation with no fork and no wiring at any
layer. The reservation create path already judges the topology (D5 wiring); activation
now parses L3 intent TOLERANTLY instead (``parse_l3_intent_tolerant``): a malformed
node's ``data.l3`` is dropped with one WARNING naming the node, and every well-formed
route is still written as booked. Phase 3 surfaces any resulting per-route provisioning
failure as a FAILED assignment row the user can retry, the same posture as a pulled
cable; it is not this module's concern.
"""

import copy
import logging
import uuid
from collections.abc import Sequence

from fastapi import HTTPException
from herd_common.fork_parent import FORK_PARENT_VERSION_GONE_ERROR
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.fork import (
    ForkConnection,
    ForkStatus_ACTIVE,
    ForkVersion,
    ReservationFork,
)
from app.models.topology import Topology, TopologyVersion
from app.schemas.fork import InstanceDevice
from app.services.canvas_nodes import strip_device_nodes
from app.services.canvas_shape import require_readable_canvas
from app.services.fork_device_set import take_device_set
from app.services.fork_instances import (
    canvas_with_instances,
    draw_in_existing_fork,
    keep_instances,
)
from app.services.fork_save_service import (
    PATH_CHOICE_ATTEMPTS,
    RestartPathChoice,
    WireSpec,
    assert_endpoints_are_members_of_the_newest_set,
    check_claims_after_choice,
    l3_row_from_spec,
    link_paths_to_json,
    load_fork_path_inputs,
    lock_port_claims,
    resolve_canvas_wiring,
)
from app.services.l3_intent import parse_l3_intent_tolerant

logger = logging.getLogger(__name__)


async def _resolve_parent_canvas(
    db: AsyncSession,
    parent_topology_id: uuid.UUID | None,
    parent_version_id: uuid.UUID | None,
) -> tuple[dict | None, uuid.UUID | None]:
    """Return (canvas_to_fork_from, pinned_version_id).

    Decision 3 Case B pins the parent TopologyVersion at activation, not at create.
    Two ways in:

    - The caller supplied an explicit parent_version_id, the version a booking was judged
      by: fork from that immutable snapshot and pin it. A version that is not stored is a
      409, never another one's canvas.
    - The caller supplied only parent_topology_id (the design's "cabling resolves
      'current' itself" branch): resolve the parent's current max TopologyVersion,
      fork from that snapshot, and pin it. This closes the create-to-activation
      window without reservations needing a second round-trip. If the parent has
      no versions yet, fall back to its live canvas with no pin.

    With no parent topology at all (Case A lazy-create, handled by the caller's
    skip) there is nothing to copy.
    """
    if parent_version_id is not None:
        version = await db.get(TopologyVersion, parent_version_id)
        if version is None:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": FORK_PARENT_VERSION_GONE_ERROR,
                    "message": "The topology version this reservation was booked from is gone",
                },
            )
        return version.canvas_data, version.id

    if parent_topology_id is not None:
        current = (
            await db.execute(
                select(TopologyVersion)
                .where(TopologyVersion.topology_id == parent_topology_id)
                .order_by(TopologyVersion.version_number.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if current is not None:
            return current.canvas_data, current.id
        topology = await db.get(Topology, parent_topology_id)
        if topology is not None:
            return topology.canvas_data, None

    return None, None


async def _snapshot_connections(
    db: AsyncSession,
    fork_id: uuid.UUID,
    specs: list[WireSpec],
    created_by: str,
) -> None:
    """Materialize already-resolved WireSpecs as fork_connections rows.

    ``create_fork`` resolves the parent canvas via the shared ``resolve_canvas_wiring``
    resolver (the same one the save-reconcile uses, issue #25 P3a) exactly once and
    reuses the resulting specs both for the issue #721 port-claim check and here, so
    the check and what actually gets written can never drift apart. Sharing the
    resolver keeps fork-on-activation and save-time wiring byte-for-byte identical,
    including multi-hop paths and shared-hop de-duplication.
    """
    for spec in specs:
        db.add(
            ForkConnection(
                fork_id=fork_id,
                device_a_id=spec.device_a_id,
                port_a=spec.port_a,
                device_b_id=spec.device_b_id,
                port_b=spec.port_b,
                layer=spec.layer,
                physical_connection_id=spec.physical_connection_id,
                edge_key=spec.edge_key,
                created_by=created_by,
            )
        )


async def _fork_of(db: AsyncSession, reservation_id: uuid.UUID) -> ReservationFork | None:
    """The reservation's fork, or None while it has none."""
    return (
        await db.execute(
            select(ReservationFork).where(ReservationFork.reservation_id == reservation_id)
        )
    ).scalar_one_or_none()


async def create_fork(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    parent_topology_id: uuid.UUID | None,
    parent_version_id: uuid.UUID | None,
    member_device_ids: set[uuid.UUID],
    created_by: str = "system",
    device_set_number: int | None = None,
    instances: Sequence[InstanceDevice] = (),
) -> ReservationFork:
    """Create (or return the existing) fork for a reservation.

    Idempotent on reservation_id: a retried activation re-POST returns the already
    created fork rather than building a second one. Deep-copies the pinned parent
    canvas, snapshots its relevant physical wiring into fork_connections, and
    writes fork_versions v1, all in one transaction.

    ``member_device_ids`` is the reservation's device set (D2, the 2026-09-04 fork
    endpoint-membership fix): ``assert_endpoints_are_members_of_the_newest_set`` runs
    against the forked canvas BEFORE the fork row is even added to the session, so a
    parent canvas naming a foreign device raises 409 and writes no reservation_fork,
    fork_connections, or fork_versions row. The idempotent early-return above skips
    the check entirely: an existing fork was already validated (or predates this
    check) and is not re-validated on a retried create.

    ADR 0014 phase 1 (issue #34), R4 review fix on 2ade362c: activation does NOT
    gate on L3 routing intent. ``parse_l3_intent_tolerant`` parses the forked
    canvas right after the membership check, dropping any malformed node's
    ``data.l3`` with a WARNING rather than refusing the create: the reservation
    was already judged bookable at create time, and drift since then (a topology
    edit, or an unreachable/changed device config) must not strand an
    otherwise-provisioned reservation with no fork and no wiring at any layer.
    Every well-formed route is still written as booked.

    Issue #721 (ADR 0006 amendment): ``lock_port_claims`` then ``assert_no_port_claims``
    run right after, against the SAME resolved specs ``_snapshot_connections`` goes on
    to write, also before the fork row is added: a parent canvas whose resolved wiring
    claims a port another ACTIVE fork already holds raises the same 409 the save path
    raises, and again writes no row. The fork's own id is pre-generated (rather than
    left to the model's default) so the claim check's cross-fork exclusion has a real
    id to compare against even though the row has not been added yet; it cannot
    exclude any of this fork's own rows regardless, since none exist until
    ``_snapshot_connections`` runs below.

    ``device_set_number`` is that of the set ``member_device_ids`` is; a lower one than
    cabling was told refuses the create (``fork_device_set``), also of a first fork.

    ``instances`` are the members a dynamic request made, which no parent draws: the new
    fork draws them, and so does the draft of one that exists (``fork_instances``).
    """
    fork, made = await _fork_of(db, reservation_id), False
    if fork is None:
        fork, made = await _make_fork(
            db,
            reservation_id,
            parent_topology_id,
            parent_version_id,
            member_device_ids,
            created_by,
            device_set_number,
            instances,
        )
    if instances and not made:
        await draw_in_existing_fork(
            db, reservation_id, instances, member_device_ids, device_set_number
        )
        await db.refresh(fork)
    return fork


async def _make_fork(
    db: AsyncSession,
    reservation_id: uuid.UUID,
    parent_topology_id: uuid.UUID | None,
    parent_version_id: uuid.UUID | None,
    member_device_ids: set[uuid.UUID],
    created_by: str,
    device_set_number: int | None,
    instances: Sequence[InstanceDevice],
) -> tuple[ReservationFork, bool]:
    """The fork of a reservation that had none when ``create_fork`` looked, and True; or
    the one another create made meanwhile, and False."""
    parent_canvas, pinned_version_id = await _resolve_parent_canvas(
        db, parent_topology_id, parent_version_id
    )
    # A parent canvas that fails the shape check is refused (409) before anything
    # is written: the fork would copy it. It is judged as written, with the edge id
    # bound, since its edge ids go into fork_connections.edge_key below.
    await require_readable_canvas(
        parent_canvas,
        kind="fork_parent",
        row_id=pinned_version_id or parent_topology_id,
        as_written=True,
    )
    # The parent topology's canvas_data was already stripped when it was written;
    # strip again here anyway (cheap, idempotent) since forking is its own write
    # boundary into fork_connections/canvas_data and fork_versions below.
    forked_canvas = (
        None if parent_canvas is None else strip_device_nodes(copy.deepcopy(parent_canvas))
    )
    await assert_endpoints_are_members_of_the_newest_set(
        db, forked_canvas, member_device_ids, reservation_id, device_set_number
    )

    forked_canvas = canvas_with_instances(
        forked_canvas, {i.id: i.as_drawn() for i in instances if i.id in member_device_ids}
    )

    # ADR 0014 phase 1 (issue #34), R4: tolerant parse, no gate, no inventory call.
    intended_routes = parse_l3_intent_tolerant(forked_canvas)

    fork_id = uuid.uuid4()
    # BB-PATH-1 and BB-PATH-5: path choice goes around the ports other active forks
    # hold; when the claim check then refuses a port path choice did not see held
    # (another fork took it in between), the transaction is rolled back, which frees
    # the locks, and path choice runs again, at most PATH_CHOICE_ATTEMPTS times.
    for attempt in range(1, PATH_CHOICE_ATTEMPTS + 1):
        graph, path_context = await load_fork_path_inputs(db, fork_id, forked_canvas)
        resolution = await resolve_canvas_wiring(
            db, forked_canvas, graph=graph, context=path_context
        )
        specs = resolution.specs
        # Before the port locks, in the order a save takes the two, and in each round, since
        # the rollback below gives it up.
        await take_device_set(db, reservation_id, device_set_number)
        # Another create of this reservation's fork that committed since the read above. The
        # row just taken makes the two take turns, and its ports are no other booking's.
        existing = await _fork_of(db, reservation_id)
        if existing is not None:
            return existing, False
        await lock_port_claims(db, specs)
        try:
            await check_claims_after_choice(db, fork_id, specs, path_context)
            break
        except RestartPathChoice as restart:
            await db.rollback()
            if attempt == PATH_CHOICE_ATTEMPTS:
                raise restart.refusal from None

    if resolution.unwireable_edges:
        # BB-PATH-3 at activation: the booking was already judged, and RES-FORK-2 makes
        # an activation refusal final, so the other links are built and the gap is
        # named once in the log (validation reports such an edge before a booking).
        logger.warning(
            "fork_links_unwireable",
            extra={
                "fork_id": str(fork_id),
                "reservation_id": str(reservation_id),
                "edge_ids": [edge.edge_id for edge in resolution.unwireable_edges],
            },
        )

    fork = ReservationFork(
        id=fork_id,
        reservation_id=reservation_id,
        parent_topology_id=parent_topology_id,
        parent_version_id=pinned_version_id,
        canvas_data=forked_canvas,
        status=ForkStatus_ACTIVE,
    )
    db.add(fork)

    # The guarded region must cover the INSERT, not just the commit (issue #304).
    # Postgres checks the reservation_id unique constraint at flush time, so on the
    # concurrent-activation race the loser's IntegrityError surfaces here, at
    # db.flush(), on the most likely interleavings: it raises immediately if the
    # winner already committed, or blocks on the winner's uncommitted index entry and
    # raises when the winner commits. A try wrapping only db.commit() lets that flush
    # error escape unhandled. _snapshot_connections's autoflushing SELECTs and the
    # fork_versions insert share the same transaction and constraints, so they belong
    # inside the guard too.
    try:
        await db.flush()
        # ADR 0014 phase 1 (issue #34): insert the tolerantly-parsed L3 routing
        # intent before _snapshot_connections, sharing this try block so an
        # activation race's IntegrityError rolls both back together with the
        # wiring snapshot.
        for device_id, routes in intended_routes.items():
            for route in routes:
                db.add(l3_row_from_spec(fork.id, device_id, route, created_by))
        await _snapshot_connections(db, fork.id, specs, created_by)
        await keep_instances(db, fork.id, instances, member_device_ids)
        db.add(
            ForkVersion(
                fork_id=fork.id,
                version_number=1,
                canvas_data=forked_canvas,
                link_paths=link_paths_to_json(resolution.link_paths),
            )
        )
        await db.commit()
    except IntegrityError:
        # A concurrent activation committed its fork first (unique reservation_id).
        # Roll back and return the winner so the contract stays idempotent. This is
        # critical for reservations.create retries: the activation->fork transition
        # is not atomic at the application level, so two concurrent PENDINGs both
        # call create_fork. The DB unique constraint on (reservation_id) serializes
        # them; the loser rolls back and fetches the winner's fork.
        await db.rollback()
        existing = await _fork_of(db, reservation_id)
        if existing is None:
            raise
        return existing, False

    await db.refresh(fork)
    return fork, True
