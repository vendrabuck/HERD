"""Transactional outbox table for the inventory service (issue #1945).

Concrete model built from the shared `OutboxMixin` against inventory's own `Base`, so
the `outbox` table lives in the inventory schema (migration 0026). A committed config
version stages its `device.activity` event here, in the version row's transaction
(`app.services.activity_events`); the relay started in `app.main` publishes unpublished
rows to the `HERD_INVENTORY` stream and prunes old published ones.
"""

from herd_common.outbox import OutboxMixin

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None


class OutboxEvent(OutboxMixin, Base):
    __tablename__ = "outbox"
    # The inventory models carry their schema per table (the Base has no
    # schema-scoped MetaData), so the outbox must too or it lands in `public`.
    __table_args__ = {"schema": _schema} if _schema else {}
