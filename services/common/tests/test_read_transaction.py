"""herd_common.read_transaction: the one way a session gives its connection back before a
long wait, on a pool whose connections can be counted."""

import pytest
from herd_common.read_transaction import end_read_transaction
from sqlalchemy import String, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.pool import AsyncAdaptedQueuePool


class Base(DeclarativeBase):
    pass


class Switch(Base):
    __tablename__ = "switches"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String)


@pytest.fixture
async def engine(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/one.db", poolclass=AsyncAdaptedQueuePool, pool_size=1
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(Switch.__table__.insert(), [{"id": 1, "name": "core"}])
    yield engine
    await engine.dispose()


async def test_the_connection_is_back_and_the_session_and_its_rows_go_on(engine):
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        row = (await db.execute(select(Switch))).scalar_one()
        assert engine.pool.checkedout() == 1
        await end_read_transaction(db)
        assert engine.pool.checkedout() == 0
        assert not db.in_transaction()
        assert row in db
        assert row.name == "core"  # still loaded: a read here would be refused
        assert engine.pool.checkedout() == 0
        row.name = "edge"
        await db.commit()
    async with async_sessionmaker(engine)() as db:
        assert (await db.execute(select(Switch.name))).scalar_one() == "edge"


async def test_a_session_in_no_transaction_takes_no_connection(engine):
    async with async_sessionmaker(engine)() as db:
        await end_read_transaction(db)
        assert engine.pool.checkedout() == 0


async def test_a_commit_that_fails_reaches_the_caller(engine, monkeypatch):
    async def lost(self):
        raise OperationalError("COMMIT", {}, Exception("gone"))

    monkeypatch.setattr(AsyncSession, "commit", lost)
    async with async_sessionmaker(engine)() as db:
        with pytest.raises(OperationalError):
            await end_read_transaction(db)
