"""Unit tests for the recipe drafting loop (ADR 0005, issue #28, phase 2).

Covers the owned-metadata injection (a model cannot weaken connection_type,
supports_dry_run, or provenance), package assembly round trip, validator
client degrade behavior with pinned wording, report-to-feedback flattening,
and the bounded draft-validate-repair loop including refine seeding, usage
accumulation across attempts, and persistence of red drafts.
"""

import base64
import io
import json
import uuid
import zipfile
from itertools import product
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app import config as config_module
from app.database import Base, engine
from app.models.recipe_draft import RecipeDraft
from app.services.llm_provider import Usage
from app.services.recipe_author import (
    RECIPE_DRAFT_UNREADABLE_DETAIL,
    RECIPE_REFINE_UNREADABLE_DETAIL,
    RECIPE_VALIDATOR_UNREACHABLE_DETAIL,
    RecipeAuthorError,
    _report_feedback,
    assemble_package_b64,
    author_recipe,
    build_metadata,
    validate_with_execution,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

USER_ID = uuid.uuid4()

GOOD_REPORT = {
    "valid": True,
    "structural": {"passed": True, "errors": []},
    "policy": {"passed": True, "errors": []},
    "schema": {"present": False, "schema": None, "error": None},
    "dry_run": {"passed": True, "methods": [], "error": None},
}

RED_REPORT = {
    "valid": False,
    "structural": {"passed": False, "errors": ["Driver class is missing required method: status"]},
    "policy": {"passed": True, "errors": []},
    "schema": {"present": False, "schema": None, "error": None},
    "dry_run": {"passed": False, "methods": [], "error": "not run"},
}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def db():
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session


class StubAI:
    """Records every draft_recipe call; returns queued responses in order."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def draft_recipe(self, **kwargs):
        self.calls.append(kwargs)
        data = self.responses.pop(0)
        return data, Usage(input_tokens=100, output_tokens=50)


def _draft_data(name="proxmox-clone"):
    return {
        "driver_py": "class Driver:\n    pass\n",
        "driver_metadata": {"name": name, "version": "1.0.0", "notes": "test"},
        "explanation": "clones a template VM",
    }


# --- build_metadata ---


def test_build_metadata_injects_owned_fields():
    draft_id = uuid.uuid4()
    metadata = build_metadata({"name": "px", "version": "2.0", "notes": "n"}, draft_id)
    assert metadata["connection_type"] == "Hypervisor"
    assert metadata["supports_dry_run"] is True
    assert metadata["draft_id"] == str(draft_id)
    assert metadata["generated_by"] == config_module.settings.ai_model
    assert metadata["generated_at"]
    assert metadata["name"] == "px"
    assert metadata["notes"] == "n"


def test_build_metadata_overrides_model_supplied_contract_fields():
    # A model trying to weaken the contract is silently overwritten.
    metadata = build_metadata(
        {"name": "x", "version": "1", "connection_type": "Management", "supports_dry_run": False},
        uuid.uuid4(),
    )
    assert metadata["connection_type"] == "Hypervisor"
    assert metadata["supports_dry_run"] is True


def test_build_metadata_defaults_when_model_omits():
    metadata = build_metadata({}, uuid.uuid4())
    assert metadata["name"] == "generated-recipe"
    assert metadata["version"] == "0.1.0"
    assert "notes" not in metadata


# --- assemble_package_b64 ---


def test_assemble_package_round_trip():
    metadata = build_metadata({"name": "x", "version": "1"}, uuid.uuid4())
    b64 = assemble_package_b64("class Driver: ...\n", metadata)
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(b64))) as zf:
        assert sorted(zf.namelist()) == ["driver.py", "driver_metadata.json"]
        assert zf.read("driver.py").decode() == "class Driver: ...\n"
        parsed = json.loads(zf.read("driver_metadata.json").decode())
    assert parsed == metadata


# --- validate_with_execution ---


async def test_validate_posts_with_internal_token(monkeypatch):
    monkeypatch.setattr(config_module.settings, "internal_api_token", "tok")
    ok = httpx.Response(200, json=GOOD_REPORT)
    with patch("httpx.AsyncClient") as mock_cls:
        instance = mock_cls.return_value.__aenter__.return_value
        instance.post = AsyncMock(return_value=ok)
        report = await validate_with_execution("cGtn")
    assert report == GOOD_REPORT
    kwargs = instance.post.await_args.kwargs
    assert kwargs["headers"] == {"X-Internal-Token": "tok"}
    assert kwargs["json"]["connection_type"] == "Hypervisor"


async def test_validate_unreachable_raises_503_pinned():
    with patch("httpx.AsyncClient") as mock_cls:
        instance = mock_cls.return_value.__aenter__.return_value
        instance.post = AsyncMock(side_effect=httpx.ConnectError("down"))
        with pytest.raises(RecipeAuthorError) as exc:
            await validate_with_execution("cGtn")
    assert exc.value.status_code == 503
    assert exc.value.message == RECIPE_VALIDATOR_UNREACHABLE_DETAIL


async def test_validate_non_200_raises_503_pinned():
    with patch("httpx.AsyncClient") as mock_cls:
        instance = mock_cls.return_value.__aenter__.return_value
        instance.post = AsyncMock(return_value=httpx.Response(500, text="boom"))
        with pytest.raises(RecipeAuthorError) as exc:
            await validate_with_execution("cGtn")
    assert exc.value.status_code == 503


# --- _report_feedback ---


def test_report_feedback_flattens_all_sections():
    report = {
        "structural": {"errors": ["missing method"]},
        "policy": {"errors": ["non-stdlib import"]},
        "dry_run": {
            "methods": [
                {"action": "login", "passed": True},
                {"action": "status", "passed": False, "error": "boom"},
                {
                    "action": "create_instance",
                    "passed": False,
                    "error": None,
                    "output": {"success": False, "error": "driver said no"},
                },
            ]
        },
    }
    text = _report_feedback(report)
    assert "structural: missing method" in text
    assert "policy: non-stdlib import" in text
    assert "dry_run: status failed: boom" in text
    assert "dry_run: create_instance failed: driver said no" in text
    assert "login" not in text


# --- keyed destroy requirement (issue #937) ---

_KEYED_STEP = "destroy_instance (no instance_ref)"


def _reference_driver_cls():
    from app.services.recipe_author import _REFERENCE_RECIPE

    namespace: dict = {}
    exec(compile(_REFERENCE_RECIPE, "reference_recipe.py", "exec"), namespace)
    return namespace["Driver"]


def test_prompt_states_the_keyed_destroy_requirement():
    """Without this the new validator step fails every draft and burns
    AI_RECIPE_MAX_ATTEMPTS: the prompt must say destroy_instance is called with
    instance_ref=None and must then find the instance by the request-id name."""
    from app.services.recipe_author import RECIPE_SYSTEM_PROMPT

    assert "destroy_instance is also called with instance_ref=None" in RECIPE_SYSTEM_PROMPT
    assert "same request-id-derived name" in RECIPE_SYSTEM_PROMPT
    assert 'name the hypervisor-side instance from context["HERD_request_id"]' in (
        RECIPE_SYSTEM_PROMPT
    )
    assert f'"{_KEYED_STEP}"' in RECIPE_SYSTEM_PROMPT
    # The validator judges create/destroy by the consumer's rule (#937 review).
    assert 'MUST return an explicit "success": True' in RECIPE_SYSTEM_PROMPT
    assert "MUST return a non-empty string instance_ref, also under dry-run" in (
        RECIPE_SYSTEM_PROMPT
    )


def test_prompt_names_the_validator_step_label_execution_reports():
    """The step label the prompt quotes must be the one execution's validator
    reports, or the repair feedback names a step the model was never told
    about. Read from execution's source by AST (separate service, no import)."""
    import ast
    from pathlib import Path

    validator = (
        Path(__file__).resolve().parents[2]
        / "execution"
        / "app"
        / "services"
        / "package_validator.py"
    )
    tree = ast.parse(validator.read_text())
    labels = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "KEYED_DESTROY_STEP" for t in node.targets)
    ]
    assert labels == [_KEYED_STEP]


@pytest.mark.parametrize("dry_run", [True, False])
def test_reference_recipe_survives_a_keyed_destroy(dry_run):
    """The reference shape the model is told to match must itself pass the
    keyed-destroy call the validator makes: instance_ref=None, no raise,
    success."""
    driver = _reference_driver_cls()({"HERD_request_id": str(uuid.uuid4()), "dry_run": dry_run})
    result = driver.destroy_instance(instance_ref=None)
    assert result["success"] is True
    by_ref = driver.destroy_instance(instance_ref="vm-1234")
    assert by_ref["success"] is True


# --- status answers the one status contract (issue #1694) ---


@pytest.mark.parametrize("dry_run", [True, False])
def test_reference_recipe_status_answers_a_top_level_bool_reachable(dry_run):
    """Every driver type answers status with a top-level bool `reachable`
    (docs/DRIVERS.md, "The `status` contract"); the reference shape the model
    is told to match must too, in both branches, or drafted recipes never
    report reachability."""
    driver = _reference_driver_cls()({"HERD_request_id": str(uuid.uuid4()), "dry_run": dry_run})
    result = driver.status()
    assert type(result["reachable"]) is bool
    assert result["reachable"] is True
    assert result.get("simulated", False) is dry_run


def test_prompt_states_the_status_contract():
    from app.services.recipe_author import RECIPE_SYSTEM_PROMPT

    assert 'status returns a top-level "reachable": bool in every branch' in RECIPE_SYSTEM_PROMPT
    assert 'except status, which reports {"reachable": False, "error": "..."}' in (
        RECIPE_SYSTEM_PROMPT
    )


def test_reference_recipe_names_create_and_keyed_destroy_alike():
    request_id = str(uuid.uuid4())
    driver = _reference_driver_cls()({"HERD_request_id": request_id, "dry_run": True})
    assert driver._instance_name() == "herd-" + request_id
    created = driver.create_instance()
    assert created["success"] is True
    assert created["instance_ref"] == "sim-herd-" + request_id
    assert driver.destroy_instance(instance_ref=None)["keyed"] is True
    assert driver.destroy_instance(instance_ref="sim-x")["keyed"] is False


def test_report_feedback_names_the_keyed_destroy_step():
    report = {
        "dry_run": {
            "methods": [
                {"action": "destroy_instance", "passed": True},
                {
                    "action": _KEYED_STEP,
                    "passed": False,
                    "error": "AttributeError: 'NoneType' object has no attribute 'upper'",
                },
            ]
        }
    }
    assert _report_feedback(report) == (
        f"dry_run: {_KEYED_STEP} failed: AttributeError: 'NoneType' object has no attribute 'upper'"
    )


# --- author_recipe loop ---


async def test_author_valid_first_attempt_persists(db):
    ai = StubAI([_draft_data()])
    with patch(
        "app.services.recipe_author.validate_with_execution",
        new=AsyncMock(return_value=GOOD_REPORT),
    ):
        draft, usage = await author_recipe(ai, db, user_id=USER_ID, prompt="make a recipe")

    assert draft.valid is True
    assert draft.attempts == 1
    assert usage.input_tokens == 100 and usage.output_tokens == 50
    metadata = json.loads(draft.driver_metadata_json)
    assert metadata["draft_id"] == str(draft.id)
    assert metadata["generated_by"] == config_module.settings.ai_model
    stored = await db.get(RecipeDraft, draft.id)
    assert stored is not None
    assert stored.user_id == USER_ID
    assert json.loads(stored.validation_json)["valid"] is True


async def test_author_repair_loop_feeds_report_back(db):
    ai = StubAI([_draft_data("v1"), _draft_data("v2")])
    validator = AsyncMock(side_effect=[RED_REPORT, GOOD_REPORT])
    with patch("app.services.recipe_author.validate_with_execution", new=validator):
        draft, usage = await author_recipe(ai, db, user_id=USER_ID, prompt="make a recipe")

    assert draft.valid is True
    assert draft.attempts == 2
    # Usage accumulated across both attempts.
    assert usage.input_tokens == 200 and usage.output_tokens == 100
    # The second call carried the validator's error and the first draft's files.
    second = ai.calls[1]
    assert "missing required method: status" in second["repair_feedback"]
    assert second["previous_driver_py"] == _draft_data()["driver_py"]
    assert json.loads(second["previous_metadata_json"])["name"] == "v1"


async def test_author_exhausts_attempts_and_persists_red_draft(db, monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_recipe_max_attempts", 2)
    ai = StubAI([_draft_data(), _draft_data()])
    with patch(
        "app.services.recipe_author.validate_with_execution",
        new=AsyncMock(return_value=RED_REPORT),
    ):
        draft, usage = await author_recipe(ai, db, user_id=USER_ID, prompt="make a recipe")

    assert draft.valid is False
    assert draft.attempts == 2
    assert len(ai.calls) == 2
    assert json.loads(draft.validation_json)["valid"] is False


async def test_author_refine_updates_in_place_and_seeds_previous(db):
    ai = StubAI([_draft_data("first")])
    with patch(
        "app.services.recipe_author.validate_with_execution",
        new=AsyncMock(return_value=GOOD_REPORT),
    ):
        first, _ = await author_recipe(ai, db, user_id=USER_ID, prompt="make a recipe")

    ai2 = StubAI([_draft_data("second")])
    with patch(
        "app.services.recipe_author.validate_with_execution",
        new=AsyncMock(return_value=GOOD_REPORT),
    ):
        refined, _ = await author_recipe(
            ai2,
            db,
            user_id=USER_ID,
            prompt=first.prompt,
            existing=first,
            admin_feedback="use the v2 API",
        )

    assert refined.id == first.id
    assert refined.attempts == 2  # 1 from the first session + 1 refine attempt
    assert json.loads(refined.driver_metadata_json)["name"] == "second"
    # The refine call was seeded with the stored files and the admin feedback.
    call = ai2.calls[0]
    assert call["repair_feedback"] == "use the v2 API"
    assert call["previous_driver_py"] == first.driver_py
    # draft_id provenance is stable across refine rounds.
    assert json.loads(refined.driver_metadata_json)["draft_id"] == str(first.id)


# --- Attempts that hold no draft (issue #2634) ---

NO_DRIVER = [{}, {"driver_py": None}, {"driver_py": ""}, {"driver_py": " \n"}, {"driver_py": ["x"]}]


def _columns(draft: RecipeDraft) -> dict:
    return {column.key: getattr(draft, column.key) for column in RecipeDraft.__table__.columns}


async def _stored_draft(db) -> RecipeDraft:
    with patch(
        "app.services.recipe_author.validate_with_execution",
        new=AsyncMock(return_value=GOOD_REPORT),
    ):
        draft, _ = await author_recipe(
            StubAI([_draft_data("stored")]), db, user_id=USER_ID, prompt="make a recipe"
        )
    return draft


@pytest.mark.parametrize("refines", [False, True], ids=["first-draft", "refinement"])
@pytest.mark.parametrize("run", ["".join(run) for run in product("grn", repeat=3)])
async def test_the_last_draft_the_model_gave_is_stored_and_never_an_answer_without_one(
    db, monkeypatch, run, refines
):
    """Every run of three attempts: `g` passes validation and ends it, `r` fails validation,
    `n` holds no driver.py."""
    monkeypatch.setattr(config_module.settings, "ai_recipe_max_attempts", 3)
    run = run[: run.index("g") + 1] if "g" in run else run
    existing = await _stored_draft(db) if refines else None
    before = _columns(existing) if refines else None
    answers = [
        {"driver_metadata": {"name": "none"}, "explanation": "none"}
        if kind == "n"
        else {**_draft_data(f"v{n}"), "driver_py": f"code {n}", "explanation": f"about {n}"}
        for n, kind in enumerate(run)
    ]
    ai = StubAI(answers)
    validator = AsyncMock(
        side_effect=[{"g": GOOD_REPORT, "r": RED_REPORT}.get(k) for k in run if k != "n"]
    )
    asking = author_recipe(
        ai,
        db,
        user_id=USER_ID,
        prompt="make a recipe",
        existing=existing,
        admin_feedback="add TLS" if refines else "",
    )
    with patch("app.services.recipe_author.validate_with_execution", new=validator):
        if set(run) == {"n"}:
            with pytest.raises(RecipeAuthorError) as raised:
                await asking
            assert (raised.value.status_code, raised.value.message) == (
                502,
                RECIPE_REFINE_UNREADABLE_DETAIL if refines else RECIPE_DRAFT_UNREADABLE_DETAIL,
            )
            usage = raised.value.usage
            assert not db.dirty and not db.new
            rows = (await db.execute(select(RecipeDraft))).scalars().all()
            assert [_columns(row) for row in rows] == ([before] if refines else [])
        else:
            draft, usage = await asking
            last = max(run.rfind("g"), run.rfind("r"))
            assert (draft.driver_py, draft.explanation) == (f"code {last}", f"about {last}")
            assert json.loads(draft.driver_metadata_json)["name"] == f"v{last}"
            assert draft.valid is (run[last] == "g")
            assert json.loads(draft.validation_json)["valid"] is draft.valid
            assert draft.attempts == len(run) + refines
    assert validator.await_count == len(run) - run.count("n")
    assert len(ai.calls) == len(run) and usage.input_tokens == 100 * len(run)
    # Each attempt is asked to correct the last draft there is, by the words that stand about it.
    files = before["driver_py"] if refines else None
    words = "add TLS" if refines else ""
    unread = False
    for n, (kind, call) in enumerate(zip(run, ai.calls, strict=True)):
        assert call["previous_driver_py"] == files
        assert words in call["repair_feedback"]
        assert call["repair_feedback"].count("could not be read") == unread, "said once"
        unread = kind == "n"
        if kind == "r":
            files, words = f"code {n}", "missing required method: status"


@pytest.mark.parametrize("answer", NO_DRIVER, ids=repr)
async def test_an_answer_without_the_text_of_a_driver_is_no_draft(db, answer, caplog):
    existing = await _stored_draft(db)
    before = _columns(existing)
    validator = AsyncMock()
    with patch("app.services.recipe_author.validate_with_execution", new=validator):
        with pytest.raises(RecipeAuthorError) as raised:
            await author_recipe(
                StubAI([{**answer, "explanation": "the model's words"}] * 3),
                db,
                user_id=USER_ID,
                prompt="p",
                existing=existing,
            )
    assert raised.value.message == RECIPE_REFINE_UNREADABLE_DETAIL
    lines = [f"recipe draft attempt {n} held no readable driver.py" for n in (1, 2, 3)]
    assert [line for line in caplog.messages if "held no" in line] == lines
    assert "the model's words" not in caplog.text
    validator.assert_not_awaited()
    await db.refresh(existing)
    assert _columns(existing) == before
