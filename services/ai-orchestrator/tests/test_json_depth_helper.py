"""The depth helpers of tests/_json_depth.py do what the depth tests rely on."""

import json
import threading

import pytest

from tests import _json_depth
from tests._json_depth import (
    deep_array,
    deep_object,
    in_a_thread_with_a_fixed_stack,
    past_the_parser_here,
    refused_depth,
    thread_stack_bytes,
)


@pytest.mark.parametrize("build", [deep_object, deep_array], ids=["object", "array"])
def test_the_depth_found_is_the_edge_and_the_document_built_is_past_it(build):
    """At the depth found `json.loads` refuses the shape and one level shallower it
    parses, in the same thread; the document built is refused there too."""

    def check() -> None:
        depth = refused_depth(build)
        with pytest.raises(RecursionError):
            json.loads(build(depth))
        json.loads(build(depth - 1))
        with pytest.raises(RecursionError):
            json.loads(past_the_parser_here(build))
        assert len(past_the_parser_here(build, at_least=3 * depth)) >= 6 * depth

    in_a_thread_with_a_fixed_stack(check)


def test_the_check_runs_in_a_thread_whose_stack_is_the_size_asked_for(monkeypatch):
    """glibc hands a new thread a freed stack from its cache when that stack is at least
    the size asked and at most four times it (issue #1895). With only a stack twice the
    size cached, the check still runs on a stack of exactly the size asked: a size no
    other test asks for, so no stack of it is cached already. Mutation: running the
    check in the first thread started, whatever its stack, runs it on the cached one."""
    if thread_stack_bytes() is None:
        pytest.skip("the C library is not glibc: no stack cache to defeat, no size to read")
    asked = 6 * 1024 * 1024 + 64 * 1024
    monkeypatch.setattr(_json_depth, "STACK_BYTES", asked)
    seen: list[int | None] = []
    previous = threading.stack_size(2 * asked)
    try:
        seed = threading.Thread(target=lambda: seen.append(thread_stack_bytes()))
        seed.start()
    finally:
        threading.stack_size(previous)
    seed.join()
    assert seen == [2 * asked]

    assert in_a_thread_with_a_fixed_stack(thread_stack_bytes) == asked
