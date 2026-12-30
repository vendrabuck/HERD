"""The column that tells whether a wiring ledger row was written since it was read."""

from sqlalchemy import Integer, text
from sqlalchemy.orm import Mapped, mapped_column


class RowRevision:
    """How many times the row was updated (WIRE-CLAIM-12). SQLAlchemy raises it in every
    UPDATE of the table, an ORM flush and an `update()` statement alike, so no writer names it.
    Only its equality at two reads of one row means anything
    (`wiring_claim.write_guard`, `read`)."""

    # An ORM flush reads the new number back in its own statement: an attribute left expired
    # could not be loaded lazily by asynchronous code.
    __mapper_args__ = {"eager_defaults": True}

    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", onupdate=text("revision + 1")
    )
