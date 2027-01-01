"""Issue #2034, unit: the bounds on the seven structured calls' model requests
(AI-PROV-22).

Every request of propose_topology, suggest_template_identity, draft_recipe, draft_devices,
map_columns, propose_template, and classify_purpose goes through
AIClient._structured_request, which gives the provider AI_STRUCTURED_CALL_TIMEOUT_S (cut to
what is left of the deadline) and runs the request under one deadline per client,
AI_STRUCTURED_DEADLINE_S from the first request. A request that would start after the deadline
is never sent.

The providers here are stand-ins for the LLMProvider protocol: one that never answers
and ignores `timeout_s` (only the deadline can end it), and one that honors `timeout_s`
the way both real providers do (AI-PROV-11). No test waits more than about a second.
"""

import asyncio
import math
import time
from typing import Any

import pytest
from app import config as config_module
from app.services.ai_client import STRUCTURED_DEADLINE_TEXT, AIClient
from app.services.llm_provider import AICallTimeoutError, AIError, ProviderResponse

from tests.test_structured_call import METHODS, _call, _Provider

# Wall-clock slack for an assertion that a call ended "at" its bound. Generous, so a
# test pinned to one slow core (`taskset -c 0`) still passes; the bounds tested are a
# few hundredths of a second, against the 300 and 600 second defaults.
SLACK_S = 2.0


class _Silent:
    """Never answers and ignores `timeout_s`: the stalled endpoint behind a provider
    that does not enforce its own timeout. Records every call's keyword arguments."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def call(self, **kwargs: Any) -> ProviderResponse:
        self.calls.append(kwargs)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class _SilentHonoringTimeout(_Silent):
    """Never answers, but ends at `timeout_s` with the error both real providers raise
    (AI-PROV-11)."""

    async def call(self, **kwargs: Any) -> ProviderResponse:
        self.calls.append(kwargs)
        timeout_s = kwargs["timeout_s"]
        try:
            await asyncio.wait_for(asyncio.Event().wait(), timeout_s)
        except TimeoutError as exc:
            raise AICallTimeoutError(f"AI call exceeded {timeout_s}s") from exc
        raise AssertionError("unreachable")


def test_the_defaults_are_three_hundred_and_six_hundred_seconds():
    """The values the PR sizes for a slow self-hosted model (docs/ENV_VARS.md)."""
    fields = config_module.Settings.model_fields
    assert fields["ai_structured_call_timeout_s"].default == 300.0
    assert fields["ai_structured_deadline_s"].default == 600.0


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_every_structured_request_is_given_the_per_request_timeout(name):
    provider = _Provider([_call(name)])
    client = AIClient(
        provider=provider,
        max_tokens=64,
        structured_call_timeout_s=7.0,
        structured_deadline_s=600.0,
    )
    await METHODS[name][0](client)
    [call] = provider.calls
    assert call["timeout_s"] == 7.0


async def test_the_client_reads_both_bounds_from_the_settings(monkeypatch):
    monkeypatch.setattr(config_module.settings, "ai_structured_call_timeout_s", 11.0)
    monkeypatch.setattr(config_module.settings, "ai_structured_deadline_s", 600.0)
    provider = _Provider([_call("suggest_identity")])
    await METHODS["suggest_identity"][0](AIClient(provider=provider, max_tokens=64))
    [call] = provider.calls
    assert call["timeout_s"] == 11.0


# Clock values, in seconds since boot, for the test below. `(now + 5.0) - now` is exactly
# 5.0 while both instants lie between the same two powers of two; it can round when `now + 5.0`
# passes the next one. The first value is just under 1,024, where a CI runner about 17
# minutes old gave 5.000000000000114; the second is just under 8,388,608, 97 days; the
# third is an ordinary large uptime, where nothing rounds.
@pytest.mark.parametrize("now", [1019.123456789, 8_388_604.3, 5_000_000.0])
async def test_a_request_is_given_no_more_than_the_time_left_of_the_deadline(monkeypatch, now):
    """With the loop's clock stopped at `now`, the first request is given the 5 seconds of
    the deadline, and one made 2 seconds later the 3 that are left.

    Each is exact but for float rounding. The deadline is the sum `now + 5.0` and the
    time left a difference from it. The sum and the second request's clock each round by
    at most half a unit in the last place of the deadline, and the difference of two
    values this near each other is exact, so one such unit (`math.ulp`, 2.3e-13 to 1.9e-9
    seconds here) is all the rounding there can be and all that is allowed."""
    clock = now
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: clock)
    rounding = math.ulp(now + 5.0)
    provider = _Provider([_call("suggest_identity"), _call("suggest_identity")])
    client = AIClient(
        provider=provider,
        max_tokens=64,
        structured_call_timeout_s=300.0,
        structured_deadline_s=5.0,
    )
    await METHODS["suggest_identity"][0](client)
    clock = now + 2.0
    await METHODS["suggest_identity"][0](client)
    first, second = provider.calls
    assert abs(first["timeout_s"] - 5.0) <= rounding
    assert abs(second["timeout_s"] - 3.0) <= rounding


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_stalled_provider_that_ignores_its_timeout_ends_at_the_deadline(name):
    """The deadline alone ends a request whose provider never gives up."""
    provider = _Silent()
    client = AIClient(
        provider=provider,
        max_tokens=64,
        structured_call_timeout_s=300.0,
        structured_deadline_s=0.05,
    )
    started = time.monotonic()
    with pytest.raises(AICallTimeoutError) as raised:
        # Bounded here too, so a broken bound fails the test instead of hanging it.
        await asyncio.wait_for(METHODS[name][0](client), SLACK_S + 1)
    elapsed = time.monotonic() - started
    assert str(raised.value) == "AI structured-call deadline of 0.05s reached"
    assert raised.value.usage is None
    assert 0.05 <= elapsed < 0.05 + SLACK_S
    # The forced request timed out; it is not asked again under auto.
    assert len(provider.calls) == 1


@pytest.mark.parametrize("name", sorted(METHODS))
async def test_a_stalled_provider_ends_at_the_per_request_timeout(name):
    provider = _SilentHonoringTimeout()
    client = AIClient(
        provider=provider,
        max_tokens=64,
        structured_call_timeout_s=0.05,
        structured_deadline_s=600.0,
    )
    started = time.monotonic()
    with pytest.raises(AICallTimeoutError) as raised:
        # Bounded here too, so a broken bound fails the test instead of hanging it.
        await asyncio.wait_for(METHODS[name][0](client), SLACK_S + 1)
    elapsed = time.monotonic() - started
    assert str(raised.value) == "AI call exceeded 0.05s"
    assert isinstance(raised.value, AIError)
    assert elapsed < 0.05 + SLACK_S
    assert len(provider.calls) == 1


async def test_no_request_is_sent_once_the_deadline_has_passed():
    """A second structured call of the same client (a repair round, a classifier
    retry) that would start after the deadline raises without reaching the provider."""
    provider = _Provider([_call("suggest_identity"), _call("suggest_identity")])
    client = AIClient(
        provider=provider,
        max_tokens=64,
        structured_call_timeout_s=300.0,
        structured_deadline_s=0.05,
    )
    await METHODS["suggest_identity"][0](client)
    await asyncio.sleep(0.06)
    with pytest.raises(AICallTimeoutError) as raised:
        await METHODS["suggest_identity"][0](client)
    assert str(raised.value) == STRUCTURED_DEADLINE_TEXT.format(deadline=0.05)
    assert len(provider.calls) == 1


async def test_the_deadline_starts_at_the_first_request_not_at_construction():
    """The client is built before the route's own work (a generate's inventory
    summary); that work does not use up the model's deadline."""
    provider = _Provider([_call("suggest_identity")])
    client = AIClient(
        provider=provider,
        max_tokens=64,
        structured_call_timeout_s=300.0,
        structured_deadline_s=0.05,
    )
    await asyncio.sleep(0.06)
    result, _usage = await METHODS["suggest_identity"][0](client)
    assert result == METHODS["suggest_identity"][3]
    assert len(provider.calls) == 1


async def test_a_provider_that_answers_within_both_bounds_is_unchanged():
    provider = _Provider([_call("propose_topology")])
    client = AIClient(
        provider=provider,
        max_tokens=64,
        structured_call_timeout_s=0.5,
        structured_deadline_s=1.0,
    )
    result, usage = await METHODS["propose_topology"][0](client)
    assert result == METHODS["propose_topology"][3]
    assert (usage.input_tokens, usage.output_tokens) == (7, 8)
