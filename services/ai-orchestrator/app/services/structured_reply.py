"""Whether a reply of the model is an answer: THE judgment of every structured call
(AI-PROV-23).

`AIClient._structured_call` passes each reply through `whole_reply` and hands its callers
nothing else, so no caller judges again what is refused here. One caller refuses more:
`AIClient._one_whole_call`, for the admin assistant (AI-PLAN-6).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH, nested_deeper_than

from app.services.llm_provider import (
    AIError,
    AIReplyCutError,
    AIReplyNotWholeError,
    ProviderResponse,
    ToolUseBlock,
    Usage,
)


def whole_reply(
    resp: ProviderResponse, tool_name: str, usage: Usage, *, repeat_is_one: bool = False
) -> ProviderResponse:
    """`resp` with at most one call, or an AIError that carries `usage`.

    A reply that stopped at a limit is no answer, whatever it holds: the end of it is
    missing, and what is left can read as a shorter answer nobody gave. Nor is one whose
    provider says that it is not to be used as it is. A reply that stopped for a reason
    nobody knows is read when the input of its call is whole, since an endpoint may have
    words of its own. Of two calls nothing says which is meant, so a reply with a second call
    is no answer. With `repeat_is_one`, calls that are all equal are one: only for a call
    where a repeat says no more than one of them does.

    A reply with no call of the tool, and no stop reason that refuses it, is returned as it
    came: what that means is the caller's to say.
    """
    if resp.stop_reason == "max_tokens":
        raise AIReplyCutError("AI reply cut at the token limit", usage=usage)
    calls = [block for block in resp.content if isinstance(block, ToolUseBlock)]
    if resp.stop_reason == "unusable":
        refusal = AIReplyNotWholeError if calls else AIError
        raise refusal("AI reply is unusable, by its provider's own word", usage=usage)
    if not any(call.name == tool_name for call in calls):
        return resp
    if resp.stop_reason == "other" and resp.input_fault == "unreadable":
        raise AIReplyNotWholeError("AI reply ends inside its call", usage=usage)
    first, *others = calls
    if not others:
        return resp
    if (
        not repeat_is_one
        or resp.input_fault is not None
        or not all(_equal_calls(first, call) for call in others)
    ):
        raise AIReplyNotWholeError(f"AI reply is not one {tool_name} call", usage=usage)
    texts = [block for block in resp.content if not isinstance(block, ToolUseBlock)]
    return replace(resp, content=[*texts, first])


def _equal_calls(one: ToolUseBlock, other: ToolUseBlock) -> bool:
    if one.name != other.name:
        return False
    # Deeper than an answer may be, so neither is compared (and `==` could not).
    if any(nested_deeper_than(call.input, JSON_OBJECT_MAX_DEPTH) for call in (one, other)):
        return False
    return _equal_values(one.input, other.input)


def _equal_values(one: Any, other: Any) -> bool:
    """Equal as JSON values: the order of an object's keys does not count, and `true` is not
    1, as it is to Python."""
    if isinstance(one, bool) or isinstance(other, bool):
        return one is other
    if isinstance(one, dict) and isinstance(other, dict):
        return one.keys() == other.keys() and all(
            _equal_values(value, other[key]) for key, value in one.items()
        )
    if isinstance(one, list) and isinstance(other, list):
        return len(one) == len(other) and all(map(_equal_values, one, other))
    return one == other
