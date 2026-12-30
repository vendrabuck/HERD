"""The number of the last device status write reservations has handed out: one row
(issue #2533, RES-HOLD-14). `app/services/status_number.py` is its one reader and writer.

A row and not a database sequence: whoever draws a number holds the row until it has read
who has the devices, and that is what makes a higher number a newer truth.
"""

from sqlalchemy import BigInteger, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base

_schema = settings.db_schema or None


class StatusWriteCounter(Base):
    __tablename__ = "status_write_counter"
    __table_args__ = {"schema": _schema} if _schema else {}

    # Always 1: the one row.
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    last_number: Mapped[int] = mapped_column(BigInteger, nullable=False)
