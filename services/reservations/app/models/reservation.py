import enum
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime

from herd_common.enums import TopologyType
from herd_common.provision_progress import ProvisionStage
from herd_common.timeutil import to_utc_instant
from sqlalchemy import (
    JSON,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    func,
)
from sqlalchemy.ext.associationproxy import AssociationProxy, association_proxy
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None
_fk_prefix = f"{settings.db_schema}." if settings.db_schema else ""

# The most characters a reservation's long-running note holds (issue #1943): the
# column's width and the request's bound (column_text) are this one value.
LONG_RUNNING_NOTE_MAX_LENGTH = 200

# The width of the stored device name (issue #2150): inventory's own
# `devices.name` column (String(255)), so every name inventory holds fits.
DEVICE_NAME_MAX_LENGTH = 255


def _as_uuid(value: uuid.UUID | str) -> uuid.UUID:
    """Coerce a device id to UUID so the proxy tolerates str or UUID inputs.

    The `device_id` column is a real Uuid (unlike the old JSON column that
    stored bare strings), and the SQLite backend requires a uuid.UUID instance.
    """
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def usable_device_name(value: object) -> str | None:
    """A device's name as a reservation keeps it (RES-CREATE-24), or None when
    inventory gave none that can be kept: not a string, empty or only white space,
    longer than the column, or holding a NUL, which PostgreSQL refuses in a text
    column. Kept exactly as given, never trimmed."""
    if not isinstance(value, str) or not value.strip():
        return None
    if len(value) > DEVICE_NAME_MAX_LENGTH or "\x00" in value:
        return None
    return value


class ReservationStatus(str, enum.Enum):
    PENDING = "PENDING"
    PENDING_PROVISION = "PENDING_PROVISION"
    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


# The statuses a reservation has ended in. While it is in any other, inventory
# refuses to delete a device it holds (the delete guard, issue #391).
ENDED_STATUSES = (
    ReservationStatus.COMPLETED,
    ReservationStatus.CANCELLED,
    ReservationStatus.FAILED,
)


class Reservation(Base):
    __tablename__ = "reservations"
    __table_args__ = {"schema": _schema} if _schema else {}

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    owner_name: Mapped[str] = mapped_column(
        String(150), nullable=True, default="", server_default=""
    )
    topology_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True, index=True
    )
    # The topology version a booking that starts at once was judged by when it named the
    # revision its caller saw (RES-TOPO-9, migration 0030). Written in the INSERT of the
    # booking and never again; `reservation_service._version_to_book` decides it. The
    # reservation's fork is made from it whichever step makes the fork, and a fork create
    # reads it with the device set (`fork_device_set.DeviceSet`), so no step passes one on.
    # NULL for every other booking and every row from before the column: the fork is then
    # made from the topology as it is stored at that moment. A bare UUID, like topology_id.
    booked_topology_version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    topology_type: Mapped[TopologyType] = mapped_column(
        Enum(TopologyType, schema=_schema), nullable=False
    )
    purpose: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Lab purpose classification (issue #646 phase 1). A plain string, not a
    # Postgres enum or a categories table (ADR 0013): validated against
    # settings.purpose_categories at write time, but a row keeps whatever
    # value it was written with even if that value later drops out of the
    # configured list. set_by/set_at record who classified it and when;
    # clearing the category (PATCH with a null body) clears all three
    # together. Owner or admin may set it in any status, including terminal.
    purpose_category: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    purpose_category_set_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True
    )
    purpose_category_set_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # AI purpose suggestion (issue #646 phase 2, ADR 0013 points 8-9). The
    # orchestrator's classify-purpose response stored verbatim:
    # {distribution, top_category, pass, model, rationale, generated_at,
    # signals_used}. `none_as_null=True` is load-bearing: the generic JSON
    # type otherwise persists a Python None as a literal JSON "null" rather
    # than SQL NULL, which would silently break every
    # `purpose_suggestion.is_(None)`/`is_not(None)` filter below (the sweep
    # reconciler's eligibility check, the review-list query, and backfill).
    # purpose_classify_requested_at is stamped at every site where a
    # reservation transitions into COMPLETED/CANCELLED/FAILED (seven today; the
    # list is in stamp_purpose_classify_requested's docstring), if it is not
    # already set; this is
    # the ONLY way a row becomes eligible for the background classifier, so
    # end-of-reservation classification and admin backfill share one
    # mechanism. purpose_classify_attempts caps sweep retries at
    # settings.purpose_classify_max_attempts. purpose_suggestion_dismissed_at
    # marks a suggestion an admin reviewed and declined, so it never resurfaces
    # on the review page even though the row keeps ai_suggested status.
    purpose_suggestion: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    purpose_suggested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    purpose_classify_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    purpose_classify_attempts: Mapped[int] = mapped_column(
        nullable=False, default=0, server_default="0"
    )
    purpose_suggestion_dismissed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    start_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    status: Mapped[ReservationStatus] = mapped_column(
        Enum(ReservationStatus, schema=_schema),
        nullable=False,
        default=ReservationStatus.ACTIVE,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    # When the row last ENTERED PENDING_PROVISION (issue #997). Written in the same
    # statement as every transition into that status (create_reservation's insert
    # and the expiration sweep's claim); never cleared, since only PENDING_PROVISION
    # rows read it. The sweep's two provisioning backstops measure
    # provision_timeout_seconds from it rather than from updated_at, which any
    # write (a purpose-category PATCH) moves. NULL on rows that predate migration
    # 0017; the backstops fall back to updated_at for those.
    provision_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # What execution last said about this reservation's request for instances (issue #2584,
    # migration 0031, RES-PROGRESS-1). Written only by
    # `provision_progress.record_progress`, from `provision.progress` events, and only
    # while the row is PENDING_PROVISION; kept afterwards.
    # progress_at: when this service last heard of work that keeps the row waiting, on its
    # own request or on one ahead of it. The dynamic timeout is measured from it.
    # signed_at: execution's own clock on the newest event that named this reservation, so
    # that one delivered late or twice changes nothing.
    # stage: a `herd_common.provision_progress.ProvisionStage`; NULL until execution has
    # taken the request up. made: how many of its instances exist.
    provision_progress_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    provision_signed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    provision_stage: Mapped[str | None] = mapped_column(String(20), nullable=True)
    provision_made: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Why a reservation with dynamic requests is FAILED, a
    # `provision_progress.ProvisionFailure`, written in the UPDATE that fails it. NULL for
    # every other row, and for one that failed before the column.
    provision_failure: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # When the row entered COMPLETED, CANCELLED, or FAILED: its real end, which an
    # early release or cancel puts before end_time (issue #1938). Written only by
    # _claim_status_transition, in the same conditional UPDATE that makes the
    # transition, with the clock its caller read before the claim; a non-terminal
    # claim never writes it and a lost claim writes nothing, so a live row reads
    # NULL and a terminal row keeps the value its one winning transition wrote.
    # Migration 0023 filled it for rows already terminal from
    # purpose_classify_requested_at (never earlier than the real end) and left the
    # rest NULL. The utilization report counts a reservation to the earlier of
    # end_time and this.
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    modified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    # Set only when an admin cancels a reservation they do not own (issue #340).
    # Owner self-cancel leaves this NULL, so a non-null value is the audit record
    # that an admin force-cancelled on the owner's behalf. modified_by stays the
    # generic last-writer field; this is the dedicated cancel-attribution field.
    cancelled_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    # ROADMAP #40: timestamp the expiration task stamps when it has emitted the
    # upcoming-expiry reminder for this reservation. Null means "not yet sent".
    # Dedupes the reminder per reservation across expiration ticks so a
    # reservation in the lead window produces exactly one expiring_soon event.
    expiry_reminder_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Durable fork-prune marker (issue #462): device ids (JSON list of UUID strings)
    # removed from this ACTIVE reservation whose fork wiring release has not yet
    # converged. Written in the SAME transaction as the device-set edit, cleared per
    # id when cabling's prune-devices call succeeds or the device is booked again
    # (RES-FORK-27), and retried each tick by the
    # expiration sweep's pending-prune reconciler while it is non-null. Null means
    # nothing pending. Stored states are exactly two: SQL NULL (nothing pending) or a
    # non-empty list. `none_as_null=True` is load-bearing (issue #1522): the generic
    # JSON type otherwise persists a Python None (an explicit None at insert, and
    # _clear_pending_fork_prune's `remaining or None`) as the JSON literal "null",
    # which matches the reconciler's `is_not(None)` filter, so every cleared row
    # stayed in its oldest-first batch of 20 forever and starved new markers. A JSON
    # "null" also loads as Python None, so compare at the SQL level (`IS NULL`) in
    # tests, never the loaded value. Migration 0018 rewrote rows stored before this,
    # and the reconciler heals any non-actionable marker it still selects
    # (_heal_non_actionable_prune_marker).
    pending_fork_prune_device_ids: Mapped[list | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    # When the pending-prune reconciler last took this row in a batch (issue #1528,
    # migration 0020). Stamped with the tick's time on every row the reconciler
    # selects, before it handles the row, by _stamp_pending_prune_attempt: a narrow
    # UPDATE of this column alone that leaves updated_at where it is. The reconciler
    # orders by it, never-stamped rows first, so a row whose prune keeps failing goes
    # to the back of the queue instead of holding the batch. Never cleared: a stamp left
    # from an earlier marker only sorts that row earlier among the stamped ones.
    pending_fork_prune_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Goes up with every change of the device set, in its transaction, so that a number
    # names one set (RES-FORK-28, migration 0027). Raised by add_devices and replace_devices,
    # the only writers of the set, on a value read under the row lock; by
    # fork_device_set.device_set_to_send past a number cabling was told by an edit that
    # never committed; and by _tell_device_set for the same reason.
    device_set_number: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # The holder's declaration that the reservation is running a long unattended test
    # (issue #1943, migration 0022). Both NULL means not declared. Written only by
    # _write_long_running (the holder's PUT and DELETE /{id}/long-running), one
    # conditional UPDATE each; declared_at keeps the first declaration's time until a
    # clear, and the note is the holder's text, stored as given (an empty or
    # whitespace-only note is NULL).
    long_running_declared_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    long_running_note: Mapped[str | None] = mapped_column(
        String(LONG_RUNNING_NOTE_MAX_LENGTH), nullable=True
    )
    # Cabling's last refusal of this reservation's fork create (migration 0025): the
    # reason HERD did not wire an ACTIVE reservation. Stored by
    # reservation_service._record_wiring_refusal only, as
    # {"reason", "ports", "ports_omitted"}: a fixed reason code, the conflicting ports
    # as validated {device_id, port} pairs (at most WIRING_REFUSAL_MAX_PORTS, the rest
    # counted in ports_omitted), never cabling's message and never the id of the
    # booking holding a port. SQL NULL when there is no refusal; `none_as_null=True`
    # is load-bearing for the same reason as on pending_fork_prune_device_ids.
    # wiring_refused_at is when the stored value last changed. Both are cleared when a
    # fork is created or the sweep sees one, and a refusal cleared that way tells the
    # owner once (reservation.wiring_unblocked, RES-FORK-25). The column is mapped as
    # `wiring_refusal_record` so that `wiring_refusal` can be the answer every
    # reservation response reads (the property below).
    wiring_refusal_record: Mapped[dict | None] = mapped_column(
        "wiring_refusal", JSON(none_as_null=True), nullable=True
    )
    wiring_refused_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Devices live in the `reservation_devices` join table (single source of truth).
    # selectin eager-loads them with the parent so reading `device_ids` during async
    # response serialization, NATS payloads, reporting, and the expiration task never
    # triggers a lazy load (MissingGreenlet). Device order is not preserved. The
    # service writes the set through `add_devices` and `replace_devices` only, which
    # keep each device's name with it (RES-CREATE-24); assigning `device_ids`, as the
    # tests do, stores memberships with no name.
    devices: Mapped[list["ReservationDevice"]] = relationship(
        "ReservationDevice",
        back_populates="reservation",
        cascade="all, delete-orphan",
        lazy="selectin",
    )
    device_ids: AssociationProxy[list[uuid.UUID]] = association_proxy(
        "devices",
        "device_id",
        creator=lambda device_id: ReservationDevice(device_id=_as_uuid(device_id)),
    )

    # Dynamic instance requests (ADR 0004, issue #32). selectin for the same
    # MissingGreenlet reason as devices: the provision_requested payload and the
    # expiration task's backstop read these outside a lazy-load context.
    dynamic_requests: Mapped[list["ReservationDynamicRequest"]] = relationship(
        "ReservationDynamicRequest",
        back_populates="reservation",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    def add_devices(self, device_ids: Iterable[uuid.UUID], names: Mapping[uuid.UUID, str]) -> None:
        """Add each device the reservation does not hold yet, with its name from
        `names`; a device `names` lacks joins with no name (RES-CREATE-24). Raises the
        set's number when a device joins (RES-FORK-28)."""
        held = {member.device_id for member in self.devices}
        joining = [d for d in dict.fromkeys(device_ids) if d not in held]
        if joining:
            self._raise_device_set_number()
        for device_id in joining:
            self.devices.append(
                ReservationDevice(device_id=device_id, device_name=names.get(device_id))
            )

    def _raise_device_set_number(self) -> None:
        # None on a row that is not stored yet: the column's default comes with the insert.
        self.device_set_number = (self.device_set_number or 0) + 1

    def replace_devices(
        self,
        device_ids: Iterable[uuid.UUID],
        names: Mapping[uuid.UUID, str],
        *,
        name_kept: bool,
    ) -> None:
        """Make `device_ids` the reservation's device set. A device that stays keeps
        its membership row, so the name it joined with; only one that has none takes
        the name in `names`, and only when `name_kept` (RES-CREATE-24). A device that
        leaves takes its row, and its name, with it. Raises the set's number when a device
        leaves, and once more when one joins (RES-FORK-28)."""
        wanted = list(device_ids)
        leaving = [m for m in self.devices if m.device_id not in wanted]
        if leaving:
            self._raise_device_set_number()
        for member in leaving:
            self.devices.remove(member)
        if name_kept:
            for member in self.devices:
                if member.device_name is None:
                    member.device_name = names.get(member.device_id)
        self.add_devices(wanted, names)

    @property
    def device_names(self) -> dict[uuid.UUID, str]:
        """The `device_names` a reservation response carries (RES-VIEW-10): each
        device's stored name, only once the reservation has ended. Until then every
        device it holds exists and its current name is read from inventory. It knows
        nothing of the caller: a route that answers another user's reservation
        withholds it (the calendar's `_withhold_from_other_users`)."""
        if self.status not in ENDED_STATUSES:
            return {}
        return {m.device_id: m.device_name for m in self.devices if m.device_name}

    @property
    def device_added_at(self) -> dict[uuid.UUID, datetime]:
        """The `device_added_at` a reservation response carries (RES-VIEW-11): when each
        device joined, only while the reservation is ACTIVE, the one status live edit
        works in. A device removed and added again has the later time, since its
        membership is a new row. It knows nothing of the caller, as `device_names`."""
        if self.status != ReservationStatus.ACTIVE:
            return {}
        return {m.device_id: to_utc_instant(m.added_at) for m in self.devices if m.added_at}

    @property
    def provisioning(self) -> dict | None:
        """The `provisioning` a reservation response carries (RES-PROGRESS-6), built by
        `provisioning_answer`. It knows nothing of the caller, as `wiring_refusal`."""
        return provisioning_answer(
            status=self.status,
            wanted=len(self.dynamic_requests),
            stage=self.provision_stage,
            made=self.provision_made,
            failure=self.provision_failure,
        )

    @property
    def wiring_refusal(self) -> dict | None:
        """The `wiring_refusal` a reservation response carries (RES-FORK-21), built
        from the stored record by `wiring_refusal_answer`. It knows nothing of the
        caller: a route that answers another user's reservation withholds it
        (the calendar's `_withhold_from_other_users`)."""
        return wiring_refusal_answer(
            self.wiring_refusal_record,
            self.wiring_refused_at,
            status=self.status,
            topology_id=self.topology_id,
            device_ids=self.device_ids,
        )


# The fork-create refusal reasons a reservation records (RES-FORK-21). Only
# `port_claimed` is retried by the sweep (RES-FORK-2).
WIRING_REFUSAL_PORT_CLAIMED = "port_claimed"
WIRING_REFUSAL_DEVICE_NOT_IN_RESERVATION = "device_not_in_reservation"
# Cabling no longer stores the version the reservation was booked from, which only the delete
# of its topology takes away.
WIRING_REFUSAL_TOPOLOGY_GONE = "topology_gone"
WIRING_REFUSAL_OTHER = "other"
WIRING_REFUSAL_REASONS = (
    WIRING_REFUSAL_PORT_CLAIMED,
    WIRING_REFUSAL_DEVICE_NOT_IN_RESERVATION,
    WIRING_REFUSAL_TOPOLOGY_GONE,
    WIRING_REFUSAL_OTHER,
)


def wiring_refusal_retrying(reason: object, topology_id: uuid.UUID | None) -> bool:
    """Whether the sweep asks cabling again for a reservation refused for `reason`
    (RES-FORK-2): a port claim on a reservation with a topology, the rows the sweep's
    missing-fork backstop reads. The answer's `retrying` and the
    reservation.wiring_refused event's `retrying` both come from here."""
    return reason == WIRING_REFUSAL_PORT_CLAIMED and topology_id is not None


# The most conflicting ports one record stores; the rest are only counted.
WIRING_REFUSAL_MAX_PORTS = 50
# The longest port name a record stores: cabling's own column width for a port
# (`fork_connections.port_a` and `port_b`, String(255)), so an honest name always fits.
WIRING_REFUSAL_PORT_MAX_LENGTH = 255


def wiring_refusal_answer(
    record: object,
    refused_at: datetime | None,
    *,
    status: ReservationStatus,
    topology_id: uuid.UUID | None,
    device_ids: list[uuid.UUID],
) -> dict | None:
    """The answer's `wiring_refusal` for one reservation (RES-FORK-21), or None.

    None unless the reservation is ACTIVE and has a stored record with its time.
    `ports` names only the stored conflicts on a device in the reservation's own
    device set as it is now; every other stored conflict (a transit device the owner
    may not be allowed to see, issue #1008) and every conflict past the stored bound
    is only counted in `other_ports`. `retrying` is true for a port claim on a
    reservation with a topology, the rows the sweep's missing-fork backstop retries.
    A stored value of an unknown shape answers the reason `other` and lists nothing
    it cannot read.
    """
    if status != ReservationStatus.ACTIVE or not isinstance(record, dict) or refused_at is None:
        return None
    reason = record.get("reason")
    if reason not in WIRING_REFUSAL_REASONS:
        reason = WIRING_REFUSAL_OTHER
    stored = record.get("ports")
    stored = stored if isinstance(stored, list) else []
    own = {str(device_id) for device_id in device_ids}
    ports = [
        {"device_id": entry["device_id"], "port": entry["port"]}
        for entry in stored
        if isinstance(entry, dict)
        and isinstance(entry.get("device_id"), str)
        and entry["device_id"] in own
        and isinstance(entry.get("port"), str)
    ]
    omitted = record.get("ports_omitted")
    if not isinstance(omitted, int) or isinstance(omitted, bool) or omitted < 0:
        omitted = 0
    return {
        "reason": reason,
        "retrying": wiring_refusal_retrying(reason, topology_id),
        "ports": ports,
        "other_ports": len(stored) - len(ports) + omitted,
        "refused_at": refused_at,
    }


class ProvisionFailure(enum.StrEnum):
    """Why a reservation with dynamic requests failed (RES-PROGRESS-5). A fixed code: no
    text of a driver or of another service is ever stored with it."""

    # Execution reported that it could not make the instances.
    CREATE_FAILED = "create_failed"
    # Nothing was heard from execution, and it had not taken the request up.
    NOT_STARTED = "not_started"
    # The request waited behind others for the longest time HERD allows.
    QUEUE_TOO_LONG = "queue_too_long"
    # Execution was at work on the request and then went silent.
    STOPPED = "stopped"
    # A step of the recipe did not end within its time limit.
    STEP_OVERRAN = "step_overran"
    # Execution ended the request without making every instance.
    GIVEN_UP = "given_up"
    # Execution made the instances and its result never arrived.
    RESULT_LOST = "result_lost"
    # The reservation's own end time came first.
    WINDOW_ENDED = "window_ended"


# What a person is told while the instances are made, by the stage execution reported.
_PROVISIONING_STATES: dict[str | None, str] = {
    None: "waiting",
    ProvisionStage.MAKING: "making",
    ProvisionStage.RETRYING: "retrying",
    ProvisionStage.FINISHED: "finishing",
    ProvisionStage.GAVE_UP: "stopped",
    ProvisionStage.STALLED: "stopped",
}


def provisioning_answer(
    *,
    status: ReservationStatus,
    wanted: int,
    stage: str | None,
    made: int | None,
    failure: str | None,
) -> dict | None:
    """The answer's `provisioning` (RES-PROGRESS-6), or None: for a reservation with
    dynamic requests while it is PENDING_PROVISION, and once it is FAILED with a stored
    reason. `made` is never above `wanted`."""
    if not wanted:
        return None
    if status == ReservationStatus.PENDING_PROVISION:
        state, failure = _PROVISIONING_STATES.get(stage, "making"), None
    elif status == ReservationStatus.FAILED and failure in set(ProvisionFailure):
        state = "failed"
    else:
        return None
    return {"state": state, "made": min(made or 0, wanted), "wanted": wanted, "failure": failure}


class ReservationDevice(Base):
    """One device membership of a reservation.

    `device_id` is a bare UUID, NOT a foreign key: devices are owned by the
    inventory service's database, so reservations cannot FK across the service
    boundary. The leading-column index on `device_id` is what makes conflict
    detection and the per-device internal lookups indexed (it replaces the GIN
    index that migration 0005 put on the old JSON column).
    """

    __tablename__ = "reservation_devices"
    # The composite primary key is the uniqueness rule. A UniqueConstraint on the
    # same columns is one Postgres drops at CREATE TABLE, so no install has it
    # (issue #1348).
    __table_args__ = (
        Index("ix_reservation_devices_device_id", "device_id"),
        *([{"schema": _schema}] if _schema else [{}]),
    )

    reservation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(f"{_fk_prefix}reservations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    device_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # The name the device had when it joined the reservation (issue #2150, migration
    # 0026, RES-CREATE-24), a name the reservation's owner could read then; never
    # refreshed. NULL when it is not known: a row written before the column, or by a
    # replica that predates it, or for a device whose record could not be read.
    device_name: Mapped[str | None] = mapped_column(String(DEVICE_NAME_MAX_LENGTH), nullable=True)

    reservation: Mapped["Reservation"] = relationship("Reservation", back_populates="devices")


class ReservationDynamicRequest(Base):
    """One requested dynamic instance of a reservation (ADR 0004, issue #32).

    `id` is the request_id the execution service keys its create idempotency
    on (the dynamic_instances ledger's unique request_id), so it must be stable
    across event redeliveries: it is minted once here at booking time.
    `template_id` is a bare UUID, NOT a foreign key: templates are owned by the
    inventory service's database, validated over HTTP at booking time.
    """

    __tablename__ = "reservation_dynamic_requests"
    __table_args__ = (
        Index("ix_reservation_dynamic_requests_reservation_id", "reservation_id"),
        *([{"schema": _schema}] if _schema else [{}]),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(f"{_fk_prefix}reservations.id", ondelete="CASCADE"),
        nullable=False,
    )
    template_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    reservation: Mapped["Reservation"] = relationship(
        "Reservation", back_populates="dynamic_requests"
    )
