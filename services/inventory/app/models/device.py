import enum
import uuid
from datetime import datetime

from herd_common.enums import TopologyType
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    Uuid,
    case,
    func,
    select,
)
from sqlalchemy.orm import Mapped, column_property, mapped_column, relationship

from app.config import settings
from app.database import Base
from app.models.port import Port

_schema = settings.db_schema or None

_template_fk = f"{_schema}.device_templates.id" if _schema else "device_templates.id"
_config_version_fk = (
    f"{_schema}.device_config_versions.id" if _schema else "device_config_versions.id"
)


class DeviceStatus(str, enum.Enum):
    AVAILABLE = "AVAILABLE"
    RESERVED = "RESERVED"
    OFFLINE = "OFFLINE"
    MAINTENANCE = "MAINTENANCE"


class Device(Base):
    __tablename__ = "devices"
    __table_args__ = {"schema": _schema} if _schema else {}

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    template_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(_template_fk),
        nullable=False,
    )
    topology_type: Mapped[TopologyType] = mapped_column(
        Enum(TopologyType, schema=_schema), nullable=False
    )
    status: Mapped[DeviceStatus] = mapped_column(
        Enum(DeviceStatus, schema=_schema),
        nullable=False,
        default=DeviceStatus.AVAILABLE,
    )
    # The newest numbered status write applied to the device (INV-STATUS-15): an older one
    # that arrives after it changes nothing. No other write of the status touches it.
    status_write_number: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    field_data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Idempotency key for the internal dynamic-instance create (issue #275). When
    # execution redelivers a provision_requested event it re-posts the same
    # request_id, so a unique constraint plus return-existing semantics converge
    # on one device row rather than orphaning a duplicate. Null for every
    # admin-created device; Postgres and SQLite both allow multiple NULLs in a
    # unique column, so those rows are unaffected.
    request_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True, unique=True
    )
    # True when the device was stored with the ports its recipe reported (INV-DYN-14):
    # those are the instance's network cards, and nobody adds, renames, or deletes one.
    # Written by the create alone.
    ports_reported: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    created_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    modified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    modified_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    current_config_version_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            _config_version_fk,
            ondelete="SET NULL",
            use_alter=True,
            name="fk_device_current_config_version",
        ),
        nullable=True,
    )
    # When the run that applied that version started, by execution's clock (issue #2296):
    # an outcome learned late never moves the pointer back over a newer apply.
    current_config_applied_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    poll_interval_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)

    template = relationship("DeviceTemplate", lazy="joined")
    ports = relationship(
        "Port", back_populates="device", lazy="select", cascade="all, delete-orphan"
    )


# How many ports a dynamic instance has (INV-DYN-15), null for every other device. Read
# with the row, so every read and answer of a device has it, and no port is looked at for
# a device that is no instance (`request_id`, INV-DYN-11).
Device.port_count = column_property(
    case(
        (
            Device.request_id.is_not(None),
            select(func.count(Port.id))
            .where(Port.device_id == Device.id)
            .correlate_except(Port)
            .scalar_subquery(),
        ),
        else_=None,
    )
)
