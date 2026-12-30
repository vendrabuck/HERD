"""Migration 0037: every stored recipe run follows the field type rule (DYN-CTX-7). The cases
are in _recipe_run_rows.py, which the live-Postgres suite runs too."""

import json
import logging

import pytest
from app.database import Base
from app.services.execution_service import REDACTED_IN_RUN, stored_run_output
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests import _recipe_run_rows as recipe_runs


@pytest.fixture
async def stage():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield recipe_runs.Stage(async_sessionmaker(engine, expire_on_commit=False))
    await engine.dispose()


async def test_every_shape_of_run(stage):
    await recipe_runs.every_shape(stage)


async def test_more_rows_than_one_batch(stage, monkeypatch):
    monkeypatch.setattr(recipe_runs.migration, "BATCH", 3)
    await recipe_runs.more_rows_than_a_batch(stage, 7)


async def test_the_count_is_logged(stage, caplog):
    await stage.seed()
    with caplog.at_level(logging.INFO):
        await stage.upgrade()
    [record] = [
        r
        for r in caplog.records
        if r.__dict__.get("action") == "recipe_run_outputs_follow_the_rule"
    ]
    changed = [c for c in recipe_runs.CASES.values() if c["after"] != c["output"]]
    assert record.rows == len(changed) > 0


@pytest.mark.parametrize(
    "case",
    [c for c in recipe_runs.CASES.values() if c["action"] == "create_instance" and c["output"]],
    ids=lambda case: case["output"][:40],
)
def test_the_form_is_the_one_a_run_gets_when_the_template_names_no_fields(case):
    """The migration states the rule by itself (it imports no product code)."""
    assert recipe_runs.migration.REDACTED == REDACTED_IN_RUN
    try:
        output = json.loads(case["output"])
    except (ValueError, RecursionError):
        return
    assert recipe_runs.migration.output_by_the_rule(case["output"]) == stored_run_output(
        output, {"template_type": "dynamic", "sections": []}
    )
