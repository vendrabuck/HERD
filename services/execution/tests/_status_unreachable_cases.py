"""The truth table of `status_output_says_unreachable` (issues #1694, #1702).

One table for the one predicate. `test_execution_service_edges.py` judges the
predicate itself on every row; `test_api_endpoints.py` drives every row that a
driver answer can produce through `POST /device-check` and `POST /execute`, so
the device check's verdict and the manual run's row are checked against the
same rows the predicate is.

Each row is the text a `status` run stores as its output (`stored`), whether
the predicate reads it as an unreachable device (`unreachable`), and the
driver's `status` return value that makes `run_driver_action` store exactly
that text (`answer`). A row whose text no driver answer can produce
(`run_driver_action` stores the `json.dumps` text of a non-empty answer, or None
for an empty or falsy one, whatever the sandbox handed it) carries
`answer=STORED_ONLY` and is judged by the predicate test alone.

None of the answers carries a falsy `success` key, so every row's run ends
`SUCCESS`; the case where the run itself failed is pinned separately.
"""

from __future__ import annotations

from dataclasses import dataclass

STORED_ONLY = object()


@dataclass(frozen=True)
class StatusCase:
    id: str
    stored: str | None
    unreachable: bool
    answer: object = STORED_ONLY


CASES: tuple[StatusCase, ...] = (
    # A present falsy `reachable` at the top level.
    StatusCase("top-false", '{"reachable": false}', True, {"reachable": False}),
    StatusCase("top-zero", '{"reachable": 0}', True, {"reachable": 0}),
    StatusCase("top-empty-string", '{"reachable": ""}', True, {"reachable": ""}),
    StatusCase("top-null", '{"reachable": null}', True, {"reachable": None}),
    StatusCase("top-empty-list", '{"reachable": []}', True, {"reachable": []}),
    StatusCase("top-empty-dict", '{"reachable": {}}', True, {"reachable": {}}),
    StatusCase(
        "top-false-with-error",
        '{"reachable": false, "error": "connection refused"}',
        True,
        {"reachable": False, "error": "connection refused"},
    ),
    StatusCase(
        "top-false-success-true",
        '{"reachable": false, "success": true, "output": {"version": "FRRouting"}}',
        True,
        {"reachable": False, "success": True, "output": {"version": "FRRouting"}},
    ),
    # A present falsy `reachable` inside a dict under `output` (the Management
    # shape the driver guide's example used before #1694).
    StatusCase(
        "nested-false",
        '{"success": true, "output": {"reachable": false}}',
        True,
        {"success": True, "output": {"reachable": False}},
    ),
    StatusCase(
        "nested-zero",
        '{"success": true, "output": {"reachable": 0}}',
        True,
        {"success": True, "output": {"reachable": 0}},
    ),
    StatusCase(
        "nested-empty-string",
        '{"success": true, "output": {"reachable": ""}}',
        True,
        {"success": True, "output": {"reachable": ""}},
    ),
    StatusCase(
        "nested-null",
        '{"success": true, "output": {"reachable": null}}',
        True,
        {"success": True, "output": {"reachable": None}},
    ),
    StatusCase(
        "nested-empty-list",
        '{"success": true, "output": {"reachable": []}}',
        True,
        {"success": True, "output": {"reachable": []}},
    ),
    StatusCase(
        "nested-empty-dict",
        '{"success": true, "output": {"reachable": {}}}',
        True,
        {"success": True, "output": {"reachable": {}}},
    ),
    StatusCase(
        "nested-false-without-success",
        '{"output": {"reachable": false}}',
        True,
        {"output": {"reachable": False}},
    ),
    # Either place saying unreachable is enough.
    StatusCase(
        "top-true-nested-false",
        '{"reachable": true, "output": {"reachable": false}}',
        True,
        {"reachable": True, "output": {"reachable": False}},
    ),
    StatusCase(
        "top-false-nested-true",
        '{"reachable": false, "output": {"reachable": true}}',
        True,
        {"reachable": False, "output": {"reachable": True}},
    ),
    # A truthy `reachable`, a non-empty string included.
    StatusCase("top-true", '{"reachable": true}', False, {"reachable": True}),
    StatusCase("top-one", '{"reachable": 1}', False, {"reachable": 1}),
    StatusCase("top-string-false", '{"reachable": "false"}', False, {"reachable": "false"}),
    # NaN is truthy. The sandbox carries it (Python's json writes and reads
    # `NaN`), and the run stores it as written, so it reads as reachable.
    StatusCase("top-nan", '{"reachable": NaN}', False, {"reachable": float("nan")}),
    StatusCase(
        "nested-true",
        '{"success": true, "output": {"reachable": true}}',
        False,
        {"success": True, "output": {"reachable": True}},
    ),
    StatusCase(
        "nested-string-false",
        '{"success": true, "output": {"reachable": "false"}}',
        False,
        {"success": True, "output": {"reachable": "false"}},
    ),
    # No `reachable` key at either place: bare data.
    StatusCase("bare-data", '{"ok": true}', False, {"ok": True}),
    StatusCase(
        "bare-version", '{"version": "FRRouting 10.2"}', False, {"version": "FRRouting 10.2"}
    ),
    StatusCase(
        "key-under-other-name",
        '{"data": {"reachable": false}}',
        False,
        {"data": {"reachable": False}},
    ),
    StatusCase(
        "nested-dict-without-key",
        '{"success": true, "output": {"version": "FRR"}}',
        False,
        {"success": True, "output": {"version": "FRR"}},
    ),
    StatusCase(
        "nested-empty-output",
        '{"success": true, "output": {}}',
        False,
        {"success": True, "output": {}},
    ),
    # An `output` that is not a dict is not read.
    StatusCase(
        "nested-string-output",
        '{"success": true, "output": "unreachable host"}',
        False,
        {"success": True, "output": "unreachable host"},
    ),
    StatusCase(
        "nested-null-output",
        '{"success": true, "output": null}',
        False,
        {"success": True, "output": None},
    ),
    StatusCase(
        "nested-list-output",
        '{"success": true, "output": [{"reachable": false}]}',
        False,
        {"success": True, "output": [{"reachable": False}]},
    ),
    # JSON that is not an object.
    StatusCase("json-array", '[{"reachable": false}]', False, [{"reachable": False}]),
    StatusCase("json-string", '"reachable: false"', False, "reachable: false"),
    StatusCase("json-number", "42", False, 42),
    StatusCase("json-true", "true", False, True),
    # No output: run_driver_action stores None for a falsy return.
    StatusCase("none-answer", None, False, None),
    StatusCase("empty-dict-answer", None, False, {}),
    StatusCase("empty-list-answer", None, False, []),
    StatusCase("false-answer", None, False, False),
    # Text a successful run never stores (`run_driver_action` stores the
    # json.dumps text of a non-empty answer, or None).
    StatusCase("empty-text", "", False),
    StatusCase("empty-object-text", "{}", False),
    StatusCase("not-json", "not json {", False),
    StatusCase("truncated-json", '{"reachable": false', False),
    StatusCase("plain-up", "up", False),
)

DRIVER_CASES: tuple[StatusCase, ...] = tuple(c for c in CASES if c.answer is not STORED_ONLY)
UNREACHABLE_DRIVER_CASES: tuple[StatusCase, ...] = tuple(c for c in DRIVER_CASES if c.unreachable)
