import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None


class ConnectionType(str, enum.Enum):
    MANAGEMENT = "Management"
    L1_SWITCH = "Layer 1 Switch"
    L2_SWITCH = "Layer 2 Switch"
    L3_SWITCH = "Layer 3 Switch"
    HYPERVISOR = "Hypervisor"


VALID_CONNECTION_TYPES = {ct.value for ct in ConnectionType}

# The widths of the columns a driver upload writes its name and file name to; the
# request bounds each by its column before anything is stored (INV-DRV-25, #1803).
# The file name is also the last component of `storage_key`, `<driver id>/<file name>`
# after an upload and `<driver id>/<32 hex>/<file name>` after a file replace (#1811),
# at most 70 characters longer than the file name, so `storage_key` holds the key of
# any file name `filename` takes (255 + 70 <= 512); the object store
# holds the file name to fewer bytes still (`app.storage.FILE_NAME_MAX_BYTES`).
NAME_MAX_LENGTH = 255
FILENAME_MAX_LENGTH = 255
STORAGE_KEY_MAX_LENGTH = 512


class DriverPackage(Base):
    __tablename__ = "driver_packages"
    __table_args__ = {"schema": _schema} if _schema else {}

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(NAME_MAX_LENGTH), nullable=False, unique=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    connection_type: Mapped[str] = mapped_column(String(50), nullable=False)
    filename: Mapped[str] = mapped_column(String(FILENAME_MAX_LENGTH), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(STORAGE_KEY_MAX_LENGTH), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    uploaded_by: Mapped[str] = mapped_column(String(255), nullable=False)
    supports_dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # ADR 0014 addendum X-G (issue #755): the driver declares it understands the
    # `virtual_router` keyword on configure_route/remove_route. Opt-in and
    # closed by default, exactly like supports_dry_run above: execution never
    # passes the keyword to a driver that has not declared it, because every
    # shipped L3 signature ends in **_ and would swallow it silently, installing
    # a VRF route into the default table and reporting success.
    supports_vrf: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    modified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
