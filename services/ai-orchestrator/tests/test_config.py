"""Unit tests for app.config: Settings validation and startup env checks.

Two issues share this module:

- Issue #338: the assistant idle-conversation TTL is configurable per
  deployment (ASSISTANT_CONVERSATION_TTL_HOURS), defaulting to today's 24h
  behavior, with 0 or negative rejected at settings-validation time rather
  than silently meaning "expire everything instantly".
- Issue #339: ANTHROPIC_API_KEY was documented (.env.example,
  config_schema.py) as a one-release fallback for AI_API_KEY, but no code
  ever read it: an operator who set only ANTHROPIC_API_KEY got no AI features
  with no signal why. The tests pin the exact startup warning wording and
  confirm the check stays silent once AI_API_KEY is set, or when
  ANTHROPIC_API_KEY was never set at all.
"""

import logging

import pytest
from app import config as config_module
from app.config import Settings
from pydantic import ValidationError


def test_default_ttl_hours_is_24():
    assert Settings().assistant_conversation_ttl_hours == 24


def test_custom_positive_ttl_hours_is_accepted():
    assert Settings(assistant_conversation_ttl_hours=1).assistant_conversation_ttl_hours == 1
    assert Settings(assistant_conversation_ttl_hours=72).assistant_conversation_ttl_hours == 72


@pytest.mark.parametrize("bad_value", [0, -1, -24])
def test_zero_or_negative_ttl_hours_rejected(bad_value):
    with pytest.raises(ValidationError) as exc_info:
        Settings(assistant_conversation_ttl_hours=bad_value)
    message = str(exc_info.value)
    assert "assistant_conversation_ttl_hours must be a positive integer" in message
    assert f"got {bad_value}" in message
    assert "expire every conversation instantly" in message


def test_warns_when_anthropic_key_set_and_ai_api_key_blank(monkeypatch, caplog):
    monkeypatch.setattr(config_module.settings, "anthropic_api_key", "sk-ant-legacy")
    monkeypatch.setattr(config_module.settings, "ai_api_key", "")

    with caplog.at_level(logging.WARNING, logger="app.config"):
        config_module.warn_if_anthropic_api_key_unused()

    assert caplog.messages == [config_module.LEGACY_ANTHROPIC_ENV_WARNING]
    assert caplog.messages[0] == (
        "ANTHROPIC_API_KEY is set but is not honored by ai-orchestrator and has no "
        "effect; set AI_API_KEY instead. AI features remain disabled until "
        "AI_API_KEY is set."
    )


def test_no_warning_when_ai_api_key_set(monkeypatch, caplog):
    """AI_API_KEY set: the legacy var being present too is harmless, no warning."""
    monkeypatch.setattr(config_module.settings, "anthropic_api_key", "sk-ant-legacy")
    monkeypatch.setattr(config_module.settings, "ai_api_key", "sk-ai-real")

    with caplog.at_level(logging.WARNING, logger="app.config"):
        config_module.warn_if_anthropic_api_key_unused()

    assert caplog.messages == []


def test_no_warning_when_anthropic_key_blank(monkeypatch, caplog):
    """Neither var set: nothing to warn about."""
    monkeypatch.setattr(config_module.settings, "anthropic_api_key", "")
    monkeypatch.setattr(config_module.settings, "ai_api_key", "")

    with caplog.at_level(logging.WARNING, logger="app.config"):
        config_module.warn_if_anthropic_api_key_unused()

    assert caplog.messages == []


# --- AI-CONF-2 (issue #1040): generation and resolver knob ranges ---


@pytest.mark.parametrize(
    "field, bad_value",
    [
        ("ai_generate_max_repairs", -1),
        ("ai_generate_max_repairs", 6),
        ("ai_resolver_candidates_per_template", 0),
        ("ai_resolver_candidates_per_template", 51),
        ("ai_resolver_max_search_steps", 0),
        ("reservation_start_grace_seconds", -1),
        ("reservation_max_duration_seconds", -1),
        ("reservation_max_start_ahead_seconds", -1),
        # Issues #2034 and #2042: a bound of 0 would refuse every request outright.
        ("ai_structured_call_timeout_s", 0),
        ("ai_structured_deadline_s", 0),
        ("ai_commit_config_deadline_s", 0),
        ("ai_structured_call_timeout_s", -1),
    ],
)
def test_generation_and_resolver_knobs_out_of_range_are_refused(field, bad_value):
    with pytest.raises(ValidationError) as exc_info:
        Settings(**{field: bad_value})
    assert field in str(exc_info.value)


@pytest.mark.parametrize(
    "field, edge_value",
    [
        ("ai_generate_max_repairs", 0),
        ("ai_generate_max_repairs", 5),
        ("ai_resolver_candidates_per_template", 1),
        ("ai_resolver_candidates_per_template", 50),
        ("ai_resolver_max_search_steps", 1),
        ("reservation_start_grace_seconds", 0),
        ("reservation_max_duration_seconds", 0),
        ("reservation_max_start_ahead_seconds", 0),
        ("ai_structured_call_timeout_s", 0.001),
        ("ai_structured_deadline_s", 0.001),
        ("ai_commit_config_deadline_s", 0.001),
    ],
)
def test_generation_and_resolver_knobs_accept_their_bounds(field, edge_value):
    assert getattr(Settings(**{field: edge_value}), field) == edge_value


# --- Deadlines set below the bound of one request under them (AI-PROV-22, AI-COMMIT-20) ---


def _deadlines(monkeypatch, *, deadline, timeout, commit_deadline, execution=30):
    settings = config_module.settings
    monkeypatch.setattr(settings, "ai_structured_deadline_s", deadline)
    monkeypatch.setattr(settings, "ai_structured_call_timeout_s", timeout)
    monkeypatch.setattr(settings, "ai_commit_config_deadline_s", commit_deadline)
    monkeypatch.setattr(settings, "execution_timeout_seconds", execution)


def test_the_defaults_warn_of_nothing(monkeypatch, caplog):
    _deadlines(monkeypatch, deadline=600.0, timeout=300.0, commit_deadline=300.0)
    with caplog.at_level(logging.WARNING, logger="app.config"):
        config_module.warn_if_deadlines_below_their_request_bounds()
    assert caplog.messages == []


def test_a_deadline_equal_to_its_request_bound_is_not_warned_of(monkeypatch, caplog):
    """The smallest honest values: a deadline that holds exactly one request, a commit
    deadline that holds exactly one push (30 plus 30)."""
    _deadlines(monkeypatch, deadline=300.0, timeout=300.0, commit_deadline=60.0)
    with caplog.at_level(logging.WARNING, logger="app.config"):
        config_module.warn_if_deadlines_below_their_request_bounds()
    assert caplog.messages == []


def test_a_structured_deadline_below_the_request_timeout_is_warned_of_once(monkeypatch, caplog):
    _deadlines(monkeypatch, deadline=120.0, timeout=300.0, commit_deadline=300.0)
    with caplog.at_level(logging.WARNING, logger="app.config"):
        config_module.warn_if_deadlines_below_their_request_bounds()
    assert caplog.messages == [
        "AI_STRUCTURED_DEADLINE_S (120) is below AI_STRUCTURED_CALL_TIMEOUT_S (300); each "
        "model request ends at the deadline, so the deadline is the real per-request "
        "bound. Raise it to at least the per-request value."
    ]


def test_a_commit_deadline_below_one_push_is_warned_of_once(monkeypatch, caplog):
    _deadlines(monkeypatch, deadline=600.0, timeout=300.0, commit_deadline=59.0)
    with caplog.at_level(logging.WARNING, logger="app.config"):
        config_module.warn_if_deadlines_below_their_request_bounds()
    assert caplog.messages == [
        "AI_COMMIT_CONFIG_DEADLINE_S (59) is below EXECUTION_TIMEOUT_SECONDS plus 30 (60); "
        "a configure that uses its whole bound is cut off at the deadline and reported "
        "unknown. Raise it to at least 60."
    ]


def test_the_commit_floor_follows_the_execution_timeout(monkeypatch, caplog):
    _deadlines(monkeypatch, deadline=600.0, timeout=300.0, commit_deadline=300.0, execution=300)
    with caplog.at_level(logging.WARNING, logger="app.config"):
        config_module.warn_if_deadlines_below_their_request_bounds()
    assert caplog.messages == [
        "AI_COMMIT_CONFIG_DEADLINE_S (300) is below EXECUTION_TIMEOUT_SECONDS plus 30 (330); "
        "a configure that uses its whole bound is cut off at the deadline and reported "
        "unknown. Raise it to at least 330."
    ]


def test_both_warnings_fire_when_both_deadlines_are_low(monkeypatch, caplog):
    _deadlines(monkeypatch, deadline=10.0, timeout=300.0, commit_deadline=10.0)
    with caplog.at_level(logging.WARNING, logger="app.config"):
        config_module.warn_if_deadlines_below_their_request_bounds()
    assert len(caplog.messages) == 2


def test_the_startup_calls_the_deadline_check_at_module_level():
    """The check runs once at process start, beside the legacy-key check (it fires at
    import, so the test reads main.py rather than importing it again)."""
    import ast
    from pathlib import Path

    tree = ast.parse((Path(config_module.__file__).parent / "main.py").read_text())
    called = {
        node.value.func.id
        for node in tree.body
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
    }
    assert "warn_if_deadlines_below_their_request_bounds" in called
