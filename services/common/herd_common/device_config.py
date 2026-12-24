"""Validate per-device configs against an allowlist before they reach a driver
sandbox or get persisted as a config version.

Originally lived in services/ai-orchestrator/app/services/config_validator.py;
moved here so the inventory service can validate config-version writes without
depending on the AI orchestrator. The orchestrator re-exports these symbols
from its old module to keep import paths stable for tests.

The schemas here are HERD's view of safe driver inputs for the `configure`
action. A driver can publish its own schema through the execution service, which
is then used in place of the registry's. Either kind is judged by the one
budgeted judgment below.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import itertools
import json
import math
import operator
import re
import threading
import time
import weakref
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Iterator
from typing import Any, NamedTuple
from urllib.parse import unquote

import jsonschema
import jsonschema._utils
import re2
import referencing

from herd_common.config_redaction import is_keyword_token, redact_command_text
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH, nested_deeper_than

# Connection types whose driver CONTRACT includes `configure` (issue #839).
# Capability comes from the contract, not a declared flag and not code
# inspection: services/execution/app/services/driver_loader.py's
# REQUIRED_METHODS lists the methods a connection type's driver must implement,
# enforced at driver load, and only "Management" requires `configure`. A
# config APPLY is therefore only ever attempted against a Management driver;
# see connection_type_supports_configure below and the parity test in
# services/execution/tests that pins this set against REQUIRED_METHODS
# directly, so the two cannot silently drift apart.
CONFIGURE_CONNECTION_TYPES: frozenset[str] = frozenset({"Management"})


def connection_type_supports_configure(connection_type: str | None) -> bool:
    """Whether a driver's connection type contract includes `configure`.

    True only for a connection type in CONFIGURE_CONNECTION_TYPES (today just
    "Management"); False for every other known type, an unknown string, and
    None. This governs the config-apply GATE only: config VERSIONS remain
    creatable for every connection type CONFIG_SCHEMAS below covers, since a
    Layer 2 or Layer 3 Switch config version stores routing/VLAN intent
    (ADR 0014) that nothing ever applies through this generic path.
    """
    return connection_type in CONFIGURE_CONNECTION_TYPES


CONFIG_SCHEMAS: dict[str, dict[str, Any]] = {
    "Management": {
        "type": "object",
        "properties": {
            "vlan": {"type": "integer", "minimum": 1, "maximum": 4094},
            "ip": {"type": "string", "minLength": 1, "maxLength": 64},
            "hostname": {"type": "string", "minLength": 1, "maxLength": 128},
            "description": {"type": "string", "maxLength": 500},
        },
        "additionalProperties": False,
    },
    "Layer 2 Switch": {
        "type": "object",
        "properties": {
            "vlan_assignments": {
                "type": "object",
                "patternProperties": {
                    "^.+$": {"type": "integer", "minimum": 1, "maximum": 4094},
                },
                "additionalProperties": False,
            },
            "description": {"type": "string", "maxLength": 500},
        },
        "additionalProperties": False,
    },
    # Generic, vendor-neutral Layer 3 forwarding config. Models a routed device
    # as a set of zoned interfaces, one or more virtual routers that each list
    # their member interfaces, and a routing table. This is deliberately not
    # tied to any vendor's config syntax; it is HERD's own representation of the
    # L3 concepts (interface, zone, virtual router, route) so the assistant can
    # reason about connectivity, e.g. an interface that exists in a zone but is
    # not a member of any virtual router (and has no route out) cannot forward.
    "Layer 3 Switch": {
        "type": "object",
        "properties": {
            "interfaces": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "minLength": 1, "maxLength": 64},
                        "ip": {"type": "string", "minLength": 1, "maxLength": 64},
                        "zone": {
                            "type": "string",
                            "enum": ["trust", "untrust", "dmz"],
                        },
                        # ADR 0014 addendum X-J (issue #756). "kind" says whether
                        # this interface is a physical port of the device
                        # (the default) or a logical construct (a loopback, an
                        # SVI, a dummy device enslaved to a VRF), which decides
                        # whether the X-K interface-level attachment check applies
                        # to a route naming it. "port" is the HERD inventory port
                        # name a physical interface corresponds to, for a device
                        # whose OS names its interfaces differently from the port
                        # names its inventory record carries; it defaults to
                        # "name", which is what a config written before X-J, and
                        # the repo's own eth0-to-eth0 fixtures, rely on.
                        "kind": {
                            "type": "string",
                            "enum": ["physical", "logical"],
                        },
                        "port": {"type": "string", "minLength": 1, "maxLength": 64},
                    },
                    "required": ["name", "zone"],
                    "additionalProperties": False,
                },
            },
            "virtual_routers": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "minLength": 1, "maxLength": 64},
                        "interfaces": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1, "maxLength": 64},
                        },
                    },
                    "required": ["name", "interfaces"],
                    "additionalProperties": False,
                },
            },
            "routes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "destination": {"type": "string", "minLength": 1, "maxLength": 64},
                        "next_hop": {"type": "string", "minLength": 1, "maxLength": 64},
                        "interface": {"type": "string", "minLength": 1, "maxLength": 64},
                    },
                    "required": ["destination", "interface"],
                    "additionalProperties": False,
                },
            },
            "description": {"type": "string", "maxLength": 500},
        },
        "additionalProperties": False,
    },
}

ALLOWED_CONFIG_KEYS: list[str] = sorted(
    {key for schema in CONFIG_SCHEMAS.values() for key in schema.get("properties", {})}
)


class ConfigValidationError(ValueError):
    """Raised when a device's proposed config fails schema validation.

    Its text never holds a value taken from the config (issue #1457), so a
    caller may return it as a 422 detail and store it on a row as is. The text
    is `<prefix>: <reason>`: `prefix` is `device` or `device '<name>'` (the
    device's name, inventory data, quoted with `repr`) and `reason` is the rest.
    They are kept apart so a caller that masks the text masks only `reason`
    and a device name can never eat the refusal (execution, CFG-EXEC-10).
    """

    def __init__(self, prefix: str, reason: str) -> None:
        super().__init__(f"{prefix}: {reason}")
        self.prefix = prefix
        self.reason = reason


class PublishedSchemaError(ValueError):
    """Raised when a driver-published schema is unsafe, not a valid schema, or one
    the schema library cannot judge a config with.

    Callers treat this as "no usable published schema" and fall back to the
    registry; a driver must never be able to break validation by shipping a
    malformed or hostile config_schema(). The text is fixed, HERD-authored words
    (an exception class name at most), never anything the driver wrote, and the
    error is raised with no cause or context, so a logged traceback cannot print
    the library's message, which quotes the schema.
    """


def _is_local_ref(ref: str) -> bool:
    """A JSON Schema $ref is local iff it is an in-document JSON Pointer.

    Anything with a scheme/authority (http://, https://, file://, a bare host)
    can cause the validator to fetch a URL, which is SSRF-shaped, so only
    fragment-only pointers like "#/$defs/x" are allowed. An empty string and a
    plain "#" are also local.
    """
    if not isinstance(ref, str):
        return False
    return ref == "" or ref.startswith("#")


PATTERN_OUTSIDE_SUPPORTED_SYNTAX = "published schema uses a pattern outside the supported syntax"


# --- What a published schema may be: its structural bounds ---------------------
#
# Judging a config with a published schema is held together by three lines. The
# first is here: a published schema is small and simple, by bounds checked in one
# pass over it before any other work is done with it (before it is cleaned, before
# any pattern is compiled by any engine, before the schema check), so no single
# keyword, pattern, reference, number, or message the judgment meets can be large.
# The second is the step budget (PUBLISHED_SCHEMA_STEP_BUDGET, below), which counts
# what the judgment does within those bounds, and the third the processor-time
# ceiling (PUBLISHED_SCHEMA_CPU_SECONDS), which does not rely on that count.
#
# The bounds were set on 2026-12-09 against the schemas HERD knows: the FRR
# management driver's (`drivers/frr_mgmt`) is 424 bytes of JSON with 5 objects (6
# with its one `false` subschema, which the object bound counts too), 19 JSON values,
# and no pattern; the registry's largest (`Layer 3 Switch`) is 1,216 bytes with 23
# objects (27 with its `false` subschemas) and 79 values; the longest string in any
# of them is 64
# characters, the largest integer 4094, and the one pattern (`^.+$`, Layer 2) is 4
# characters. The longest array in any of them holds 3 items (the Layer 3 `zone`
# `enum`; the FRR driver's schema holds none): PUBLISHED_SCHEMA_MAX_ARRAY_ITEMS
# leaves more than eight times that. The value of an `enum` keyword is held by
# PUBLISHED_SCHEMA_MAX_VALUES instead (`_member_place`), so a list of the IANA time
# zones (about 600 values) or of interface types (about 290) can be one; the
# draft 2020-12 meta-schema checks no uniqueness of an `enum`'s items. The deepest
# of them nests 7 levels (Layer 3); PUBLISHED_SCHEMA_MAX_DEPTH is the bound execution
# already holds a schema to where it is captured (CFG-SCHEMA-14).
PUBLISHED_SCHEMA_MAX_BYTES = 65_536
PUBLISHED_SCHEMA_MAX_OBJECTS = 200
PUBLISHED_SCHEMA_MAX_VALUES = 2_000
PUBLISHED_SCHEMA_MAX_ARRAY_ITEMS = 256
PUBLISHED_SCHEMA_MAX_STRING_CHARS = 1_024
PUBLISHED_SCHEMA_MAX_INTEGER_BITS = 64
PUBLISHED_SCHEMA_MAX_PATTERNS = 64
PUBLISHED_SCHEMA_MAX_PATTERN_CHARS = 256
# The nesting bound of execution's capture (CFG-SCHEMA-14), the schema itself level 1.
PUBLISHED_SCHEMA_MAX_DEPTH = JSON_OBJECT_MAX_DEPTH + 1

SCHEMA_TOO_LARGE = f"published schema is larger than {PUBLISHED_SCHEMA_MAX_BYTES} bytes of JSON"
SCHEMA_TOO_MANY_OBJECTS = (
    f"published schema holds more than {PUBLISHED_SCHEMA_MAX_OBJECTS} JSON objects"
)
SCHEMA_TOO_MANY_VALUES = (
    f"published schema holds more than {PUBLISHED_SCHEMA_MAX_VALUES} JSON values"
)
SCHEMA_ARRAY_TOO_LONG = (
    f"published schema holds an array of more than {PUBLISHED_SCHEMA_MAX_ARRAY_ITEMS} items"
)
SCHEMA_STRING_TOO_LONG = (
    f"published schema holds a string longer than {PUBLISHED_SCHEMA_MAX_STRING_CHARS} characters"
)
SCHEMA_INTEGER_TOO_LARGE = (
    f"published schema holds an integer of more than {PUBLISHED_SCHEMA_MAX_INTEGER_BITS} bits"
)
SCHEMA_NUMBER_NOT_FINITE = "published schema holds a number that is not finite"
SCHEMA_TOO_DEEP = f"published schema nests deeper than {PUBLISHED_SCHEMA_MAX_DEPTH} levels"
SCHEMA_TOO_MANY_PATTERNS = (
    f"published schema holds more than {PUBLISHED_SCHEMA_MAX_PATTERNS} patterns"
)
SCHEMA_PATTERN_TOO_LONG = (
    f"published schema holds a pattern longer than {PUBLISHED_SCHEMA_MAX_PATTERN_CHARS} characters"
)


# Where `_structural_problem` finds a value, by JSON Schema position: data (any value
# whose keys are not keywords), a schema the library can enter by its position (the
# root, a value under `_SUBSCHEMA_VALUE_KEYWORDS`, an item under
# `_SUBSCHEMA_LIST_KEYWORDS`, a member value under `_SUBSCHEMA_MAP_KEYWORDS`), a list
# or an object of such schemas, and the list an `enum` keyword of such a schema holds.
_DATA = 0
_SCHEMA = 1
_SCHEMA_LIST = 2
_SCHEMA_MAP = 3
_ENUM_VALUES = 4


def _member_place(place: int, key: Any, value: Any) -> int:
    """The position of `value`, found under `key` in an object at `place`."""
    if place == _SCHEMA_MAP:
        return _SCHEMA
    if place != _SCHEMA:
        return _DATA
    if key == "enum" and isinstance(value, list):
        return _ENUM_VALUES
    if key in _SUBSCHEMA_VALUE_KEYWORDS:
        return _SCHEMA
    if key in _SUBSCHEMA_LIST_KEYWORDS and isinstance(value, list):
        return _SCHEMA_LIST
    if key in _SUBSCHEMA_MAP_KEYWORDS and isinstance(value, dict):
        return _SCHEMA_MAP
    return _DATA


def _checked_place(place: int, key: Any, value: Any) -> int:
    """The position of `value`, found under `key` in an object at `place`, as the
    schema check reads it: _SCHEMA is a value the check reads as a schema, _SCHEMA_LIST
    a list whose items are, _SCHEMA_MAP an object whose member values are, and _DATA
    everything else, whatever its key. It differs from `_member_place`, which follows
    the judgment: the check also reads the member values of `dependencies` as schemas
    (`_CHECKED_SUBSCHEMA_MAP_KEYWORDS`). A tuple is a list, which its JSON text makes
    it."""
    if place == _SCHEMA_MAP:
        return _SCHEMA
    if place != _SCHEMA:
        return _DATA
    if key in _SUBSCHEMA_VALUE_KEYWORDS:
        return _SCHEMA
    if key in _SUBSCHEMA_LIST_KEYWORDS and isinstance(value, (list, tuple)):
        return _SCHEMA_LIST
    if key in _CHECKED_SUBSCHEMA_MAP_KEYWORDS and isinstance(value, dict):
        return _SCHEMA_MAP
    return _DATA


def _structural_problem(schema: Any) -> str | None:
    """The fixed text of the first structural bound `schema` exceeds, or None.

    One walk, which stops as soon as a bound is exceeded: it counts each value
    when it reaches the object or array holding it (by `len`, before iterating),
    so it never iterates more than PUBLISHED_SCHEMA_MAX_VALUES values, and it adds
    up a lower bound of the JSON text's length (each string's length plus its
    quotes), so it stops early on a schema far past PUBLISHED_SCHEMA_MAX_BYTES; the
    exact length is checked by the caller once the walk has passed. Every object is
    counted toward PUBLISHED_SCHEMA_MAX_OBJECTS, wherever it sits, since a `$ref`
    can make any of them a schema, and so is every `true`, `false`, or list the
    schema check reads as a schema (`_checked_place`): from the root, and from each
    schema so read, the value of a `_SUBSCHEMA_VALUE_KEYWORDS` key, an item of a
    `_SUBSCHEMA_LIST_KEYWORDS` list, and a member value of a
    `_CHECKED_SUBSCHEMA_MAP_KEYWORDS` object (a member of `dependencies` is also read
    as an array of strings). Such a list is also an array, its items counted as
    values. A `true`, `false`, or list inside data counts as a value only, whatever
    its key. The count is of the schema as published, before the cleaning, which can
    delete a counted member (one named `$id` in a map a `$ref` lands on) and moves
    none, so it can be higher than what the check then reads, never lower. Every array,
    data included, is held to
    PUBLISHED_SCHEMA_MAX_ARRAY_ITEMS by its length before its items are counted,
    except the value of an `enum` keyword of a schema the library can enter by its
    position (`_member_place`), which only PUBLISHED_SCHEMA_MAX_VALUES holds, with
    every other bound; an array inside one of its values, and the value of an
    `enum` key that is data (a property named `enum`, a key of a `const` or
    `default` value), keep the array bound. Every object and array is held to
    PUBLISHED_SCHEMA_MAX_DEPTH levels, the schema itself level 1, as
    `json_depth.nested_deeper_than` counts them. A
    pattern is every string value of a `pattern` key and every key of an object
    under a `patternProperties` key, in any object of the schema, so the count and
    the length bound cover every pattern the read compiles, wherever it sits, and
    every pattern the judgment can match.
    """
    objects = 0
    patterns = 0
    values = 1
    size = 0
    # Each entry: a value, its position as the schema check reads it
    # (`_checked_place`), its position as the judgment enters it (`_member_place`), and
    # its level (the schema itself level 1).
    stack: list[tuple[Any, int, int, int]] = [(schema, _SCHEMA, _SCHEMA, 1)]
    while stack:
        node, checked, place, level = stack.pop()
        if level > PUBLISHED_SCHEMA_MAX_DEPTH and isinstance(node, (dict, list, tuple)):
            return SCHEMA_TOO_DEEP
        if isinstance(node, str):
            if len(node) > PUBLISHED_SCHEMA_MAX_STRING_CHARS:
                return SCHEMA_STRING_TOO_LONG
            size += len(node) + 2
        elif isinstance(node, bool) or node is None:
            size += 4
        elif isinstance(node, int):
            if node.bit_length() > PUBLISHED_SCHEMA_MAX_INTEGER_BITS:
                return SCHEMA_INTEGER_TOO_LARGE
            size += 1
        elif isinstance(node, float):
            if not math.isfinite(node):
                return SCHEMA_NUMBER_NOT_FINITE
            size += 3
        elif isinstance(node, dict):
            objects += 1
            if objects > PUBLISHED_SCHEMA_MAX_OBJECTS:
                return SCHEMA_TOO_MANY_OBJECTS
            values += len(node)
            if values > PUBLISHED_SCHEMA_MAX_VALUES:
                return SCHEMA_TOO_MANY_VALUES
            size += 2
            for key, value in node.items():
                if isinstance(key, str):
                    if len(key) > PUBLISHED_SCHEMA_MAX_STRING_CHARS:
                        return SCHEMA_STRING_TOO_LONG
                    size += len(key) + 4
                value_checked = _checked_place(checked, key, value)
                if value_checked == _SCHEMA and isinstance(value, (bool, list, tuple)):
                    objects += 1
                    if objects > PUBLISHED_SCHEMA_MAX_OBJECTS:
                        return SCHEMA_TOO_MANY_OBJECTS
                if key == "pattern" and isinstance(value, str):
                    names: Iterable[Any] = (value,)
                    found = 1
                elif key == "patternProperties" and isinstance(value, dict):
                    names = value
                    found = len(value)
                else:
                    found = 0
                if found:
                    patterns += found
                    if patterns > PUBLISHED_SCHEMA_MAX_PATTERNS:
                        return SCHEMA_TOO_MANY_PATTERNS
                    for name in names:
                        if isinstance(name, str) and len(name) > PUBLISHED_SCHEMA_MAX_PATTERN_CHARS:
                            return SCHEMA_PATTERN_TOO_LONG
                stack.append((value, value_checked, _member_place(place, key, value), level + 1))
        elif isinstance(node, (list, tuple)):
            if place != _ENUM_VALUES and len(node) > PUBLISHED_SCHEMA_MAX_ARRAY_ITEMS:
                return SCHEMA_ARRAY_TOO_LONG
            values += len(node)
            if values > PUBLISHED_SCHEMA_MAX_VALUES:
                return SCHEMA_TOO_MANY_VALUES
            size += 2
            item_checked = _SCHEMA if checked == _SCHEMA_LIST else _DATA
            item_place = _SCHEMA if place == _SCHEMA_LIST else _DATA
            for item in node:
                if item_checked == _SCHEMA and isinstance(item, (bool, list, tuple)):
                    objects += 1
                    if objects > PUBLISHED_SCHEMA_MAX_OBJECTS:
                        return SCHEMA_TOO_MANY_OBJECTS
                stack.append((item, item_checked, item_place, level + 1))
        else:
            size += 1
        if size > PUBLISHED_SCHEMA_MAX_BYTES:
            return SCHEMA_TOO_LARGE
    return None


def published_schema_text(schema: Any) -> tuple[str | None, str | None]:
    """`(text, None)` for a published schema within the structural bounds, where
    `text` is its JSON text as `json.dumps` writes it (the form execution stores);
    `(None, problem)` otherwise, `problem` being the fixed text of the first bound
    it exceeds, or `published schema could not be read (<ClassName>)` when it has
    no JSON text (a value JSON cannot hold). The
    structural walk runs first, so the text is only written for a schema that walk
    has passed, then its length is held to PUBLISHED_SCHEMA_MAX_BYTES."""
    problem = _structural_problem(schema)
    if problem is not None:
        return None, problem
    try:
        text = json.dumps(schema)
    except Exception as exc:
        problem = f"published schema could not be read ({type(exc).__name__})"
    if problem is not None:
        return None, problem
    if len(text) > PUBLISHED_SCHEMA_MAX_BYTES:
        return None, SCHEMA_TOO_LARGE
    return text, None


# What reading a published schema came to, by its JSON text: the cleaned schema's
# JSON text, or the fixed text of its refusal. A small LRU, so a schema judged
# again is not read again and the memo cannot grow past _READ_MEMO_ENTRIES.
_READ_MEMO_ENTRIES = 64
_READ_MEMO: OrderedDict[str, tuple[str | None, str | None]] = OrderedDict()
_READ_MEMO_LOCK = threading.Lock()


def _read_published_text(text: str) -> tuple[str | None, str | None]:
    """`(cleaned_text, None)` or `(None, refusal)` for a published schema's JSON
    text, memoized by that text. The result is computed from the text alone (the
    schema read back from it), so equal texts always share one answer."""
    with _READ_MEMO_LOCK:
        found = _READ_MEMO.get(text)
        if found is not None:
            _READ_MEMO.move_to_end(text)
            return found
    found = _read_published_uncached(text)
    with _READ_MEMO_LOCK:
        _READ_MEMO[text] = found
        _READ_MEMO.move_to_end(text)
        while len(_READ_MEMO) > _READ_MEMO_ENTRIES:
            _READ_MEMO.popitem(last=False)
    return found


class _PatternRefused(Exception):
    """A pattern the schema check reads is one the read refuses (`_ReadPatterns`):
    `text` is the fixed text of the refusal."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


class _ReadPatterns:
    """One read of a published schema: the patterns it has compiled with RE2, the
    instructions of their programs together (ONE count per read, shared by the
    patterns the judgment can match and the patterns only the schema check reads,
    each distinct pattern counted once), and its processor-time clock, read from the
    read's start against PUBLISHED_SCHEMA_READ_CPU_SECONDS."""

    __slots__ = ("clock", "deadline", "instructions", "seen")

    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        self.deadline = clock() + PUBLISHED_SCHEMA_READ_CPU_SECONDS
        self.instructions = 0
        self.seen: set[str] = set()

    def past_the_ceiling(self) -> str | None:
        """READ_CEILING_TEXT once the read's clock has passed its ceiling, else None."""
        if self.clock() > self.deadline:
            return READ_CEILING_TEXT
        return None

    def add(self, pattern: str) -> str | None:
        """Compile `pattern` (once per read), count its program, and read the clock;
        the fixed text of the refusal when RE2 cannot compile it, the count passes
        PATTERN_INSTRUCTION_LIMIT, or the read has passed its ceiling, else None."""
        if pattern in self.seen:
            return None
        self.seen.add(pattern)
        try:
            self.instructions += _published_pattern(pattern).programsize
        except Exception:
            return PATTERN_OUTSIDE_SUPPORTED_SYNTAX
        if self.instructions > PATTERN_INSTRUCTION_LIMIT:
            return PATTERNS_PAST_THE_LIMIT
        return self.past_the_ceiling()


def _schema_check_formats(read: _ReadPatterns) -> jsonschema.FormatChecker:
    """The draft 2020-12 format checks the schema check runs for one read, with
    `regex` checked by RE2 in place of Python's `re`; every other format check is the
    library's own. A pattern is a valid regex when the read's count takes it
    (`_ReadPatterns.add`); one it refuses raises _PatternRefused, which the check
    does not catch, so the read refuses the schema with that refusal's text."""

    def regex(instance: object) -> bool:
        if not isinstance(instance, str):
            return True
        refusal = read.add(instance)
        if refusal is not None:
            raise _PatternRefused(refusal)
        return True

    checker = jsonschema.FormatChecker(formats=())
    checker.checkers = {
        **jsonschema.Draft202012Validator.FORMAT_CHECKER.checkers,
        "regex": (regex, ()),
    }
    return checker


def _release_check_errors(error: Any) -> None:
    """Undo the links between the schema check's refusal and the errors it holds, at
    every level (each held error points back at the error holding it), so none of
    them is kept past the read by those links. Iterative, linear in the errors."""
    pending = [error]
    while pending:
        holder = pending.pop()
        held = list(holder.context or ())
        holder.context = []
        for child in held:
            child.parent = None
        pending.extend(held)


def _read_published_uncached(text: str) -> tuple[str | None, str | None]:
    """Clean the schema, compile with RE2 the patterns the judgment can use, then
    check it, in that order. The schema check reads every `pattern` value and
    `patternProperties` name the draft 2020-12 meta-schema reaches (also under
    `dependencies`, which the judgment never enters) and compiles each with RE2
    through the same count (`_ReadPatterns`), never with Python's `re`, so no
    published pattern is compiled by Python's `re` and the programs one read compiles
    come to at most PATTERN_INSTRUCTION_LIMIT instructions. The check reads
    `_schema_to_check(cleaned)`, so it never compares the items of an array that the
    meta-schema requires to hold distinct strings and that holds an item other than a
    string; the read keeps `cleaned`. A refusal of the check is released
    (`_release_check_errors`) before the read returns.

    The read's processor-time clock (`_read_cpu_clock`) starts here and is read after
    the cleaning, after each pattern compiled (`_ReadPatterns.add`), and after the
    schema check; at the first reading past PUBLISHED_SCHEMA_READ_CPU_SECONDS the read
    refuses with READ_CEILING_TEXT, so it ends by the ceiling plus the work between
    two readings. A step that fails on its own (a refusal of the cleaning, a pattern,
    or the check) refuses with that step's text."""
    # Each failure is recorded and returned after its `except` clause, so nothing
    # that could carry the library's text is kept.
    failure: str | None = None
    read = _ReadPatterns(_read_cpu_clock)
    try:
        cleaned, schemas = _clean_published_schema(json.loads(text))
    except PublishedSchemaError as exc:
        failure = str(exc)
    except Exception as exc:
        failure = f"published schema could not be read ({type(exc).__name__})"
    if failure is None:
        failure = read.past_the_ceiling()
    if failure is not None:
        return None, failure
    patterns: set[str] = set()
    for node in schemas:
        pattern = node.get("pattern")
        if isinstance(pattern, str):
            patterns.add(pattern)
        properties = node.get("patternProperties")
        if isinstance(properties, dict):
            patterns.update(name for name in properties if isinstance(name, str))
    for pattern in sorted(patterns):
        failure = read.add(pattern)
        if failure is not None:
            return None, failure
    try:
        jsonschema.Draft202012Validator.check_schema(
            _schema_to_check(cleaned), format_checker=_schema_check_formats(read)
        )
        cleaned_text = json.dumps(cleaned)
    except _PatternRefused as exc:
        failure = exc.text
    except jsonschema.exceptions.SchemaError as exc:
        _release_check_errors(exc)
        failure = "published schema is not a valid JSON Schema (draft 2020-12)"
    except Exception as exc:
        failure = f"published schema could not be read ({type(exc).__name__})"
    if failure is None:
        failure = read.past_the_ceiling()
    if failure is not None:
        return None, failure
    return cleaned_text, None


def _sanitize_published_schema(schema: Any) -> dict[str, Any]:
    """Validate-and-clean a driver-published schema before it is ever used.

    First the structural bounds (`published_schema_text`): a schema past one is
    unusable for every config with that bound's fixed text. What follows is
    memoized per process by the schema's JSON text (`_read_published_text`, at most
    _READ_MEMO_ENTRIES texts), a refusal included, and is computed from the schema
    read back from that text.

    Security posture (SSRF): a driver could point `$ref` or `$id` at an internal
    URL and the validator would try to FETCH it. So, in every schema the library
    can enter (`_clean_published_schema` says which):
      - reject the whole schema if any `$ref` is non-local (raises
        PublishedSchemaError; the caller falls back to the registry), and
      - strip every `$id`/`$anchor` so no remote base URI can be established.
    Then every pattern of the schemas the library can enter (a `pattern` string, a
    `patternProperties` name) is compiled with RE2, the engine the published path
    matches with (`_published_pattern`), each distinct pattern once, in sorted
    order: the first one RE2 cannot compile raises PublishedSchemaError with
    PATTERN_OUTSIDE_SUPPORTED_SYNTAX, and patterns whose programs come to more than
    PATTERN_INSTRUCTION_LIMIT instructions together raise it with
    PATTERNS_PAST_THE_LIMIT. Only then is the schema pinned to JSON Schema draft
    2020-12 and checked with Draft202012Validator.check_schema, and rejected if
    invalid (the check reads the copy `_schema_to_check` gives); the check's `regex`
    format compiles with RE2 through the same count
    (`_ReadPatterns`, one per read), so a pattern in a place only the check reads
    (under `dependencies`) raises PATTERN_OUTSIDE_SUPPORTED_SYNTAX when RE2 cannot
    compile it and PATTERNS_PAST_THE_LIMIT when it takes the count past the limit,
    the programs one read compiles come to at most PATTERN_INSTRUCTION_LIMIT
    instructions wherever their patterns sit, and Python's `re` compiles no
    published pattern. The cleaning, the compiles, and the check are held to
    PUBLISHED_SCHEMA_READ_CPU_SECONDS of the thread's processor time, read after the
    cleaning, after each compile, and after the check: a read past it raises
    PublishedSchemaError with READ_CEILING_TEXT. Any other error a step raises is the
    schema's too, since no config is involved yet: it raises PublishedSchemaError with
    the fixed text `published schema could not be read (<ClassName>)`.

    Returns a NEW sanitized dict; the input is not mutated.
    """
    if not isinstance(schema, dict):
        raise PublishedSchemaError("published schema is not a JSON object")

    text, problem = published_schema_text(schema)
    if problem is not None:
        raise PublishedSchemaError(problem)
    cleaned_text, failure = _read_published_text(text)
    if failure is not None:
        raise PublishedSchemaError(failure)
    try:
        return json.loads(cleaned_text)
    except Exception as exc:
        failure = f"published schema could not be read ({type(exc).__name__})"
    raise PublishedSchemaError(failure)


# Where a draft 2020-12 schema holds subschemas: the keywords whose value is one
# subschema, a list of them, or an object whose values are subschemas. These are
# the sets the `referencing` library walks as a draft 2020-12 schema's subresources,
# so the cleaner treats as a schema exactly what the library can enter as one. Every
# other value is data (`const`, `enum`, `default`, `examples`, `required`, a key
# HERD does not know) and is copied as it is.
_SUBSCHEMA_VALUE_KEYWORDS = frozenset(
    {
        "additionalProperties",
        "contains",
        "contentSchema",
        "else",
        "if",
        "items",
        "not",
        "propertyNames",
        "then",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
)
_SUBSCHEMA_LIST_KEYWORDS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_SUBSCHEMA_MAP_KEYWORDS = frozenset(
    {"$defs", "definitions", "dependentSchemas", "patternProperties", "properties"}
)
# The objects whose member values the schema check reads as subschemas: the maps
# above, and `dependencies`, which the draft 2020-12 meta-schema also checks (the
# judgment never enters it).
_CHECKED_SUBSCHEMA_MAP_KEYWORDS = _SUBSCHEMA_MAP_KEYWORDS | {"dependencies"}

# Where the draft 2020-12 meta-schema requires an array of distinct strings (its
# `simpleTypes` array and its `stringArray`, each with `uniqueItems`): the value of
# `type` and of `required`, and each member value of `dependentRequired` and of
# `dependencies` that is an array, in every schema the check reads.
_STRING_SET_KEYWORDS = frozenset({"required", "type"})
_STRING_SET_MAP_KEYWORDS = frozenset({"dependencies", "dependentRequired"})


def _not_strings(value: Any) -> bool:
    """Whether `value` is an array holding an item that is not a string."""
    return isinstance(value, list) and not all(isinstance(item, str) for item in value)


def _string_sets_not_of_strings(schema: dict[str, Any], *, replace: bool) -> bool:
    """Whether an array of `_STRING_SET_KEYWORDS` or `_STRING_SET_MAP_KEYWORDS` in a
    schema the check reads holds an item that is not a string; with `replace`, each
    such array in `schema` is made `[null]` in place. One walk over the schemas the
    check reads (the root and each value, item, or member value under
    `_SUBSCHEMA_VALUE_KEYWORDS`, `_SUBSCHEMA_LIST_KEYWORDS`, and
    `_CHECKED_SUBSCHEMA_MAP_KEYWORDS`), each visited once, linear in the schema."""
    found = False
    stack: list[dict[str, Any]] = [schema]
    while stack:
        node = stack.pop()
        for key, value in node.items():
            if key in _STRING_SET_KEYWORDS:
                if _not_strings(value):
                    if not replace:
                        return True
                    found = True
                    node[key] = [None]
            elif key in _STRING_SET_MAP_KEYWORDS:
                if isinstance(value, dict):
                    for name, member in value.items():
                        if _not_strings(member):
                            if not replace:
                                return True
                            found = True
                            value[name] = [None]
                        elif key == "dependencies" and isinstance(member, dict):
                            stack.append(member)
            elif key in _SUBSCHEMA_VALUE_KEYWORDS:
                if isinstance(value, dict):
                    stack.append(value)
            elif key in _SUBSCHEMA_LIST_KEYWORDS:
                if isinstance(value, list):
                    stack.extend(item for item in value if isinstance(item, dict))
            elif key in _SUBSCHEMA_MAP_KEYWORDS and isinstance(value, dict):
                stack.extend(member for member in value.values() if isinstance(member, dict))
    return found


def _schema_to_check(cleaned: dict[str, Any]) -> dict[str, Any]:
    """The schema the schema check reads for `cleaned`: `cleaned` itself, or, when an
    array the meta-schema requires to hold distinct strings holds an item that is not
    a string (`_string_sets_not_of_strings`), a copy in which each such array is
    `[null]`. The meta-schema refuses both arrays at the same keyword and the check
    reads no pattern in either, so in the copy the check meets the same first refusal
    as in `cleaned` (a pattern it refuses first included) without comparing the items
    of such an array; an array of strings, which the check compares in sorted order,
    is never replaced. At most two walks and one copy, each linear in the schema."""
    if not _string_sets_not_of_strings(cleaned, replace=False):
        return cleaned
    checked = _copy_json(cleaned)
    _string_sets_not_of_strings(checked, replace=True)
    return checked


# The keywords that can establish a base URI or switch the dialect, dropped from
# every schema the library can enter, so no remote base can be resolved against a
# local `$ref` or by a `$dynamicRef`, and every schema is judged as draft 2020-12.
_BASE_URI_KEYWORDS = frozenset({"$id", "$anchor", "$dynamicAnchor", "$dynamicRef", "$schema"})

_NOWHERE = object()


def _copy_json(node: Any) -> Any:
    """A copy of a JSON value: new dicts and lists, the same scalars."""
    if isinstance(node, dict):
        return {key: _copy_json(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_copy_json(item) for item in node]
    return node


def _pointer_target(root: Any, ref: str) -> Any:
    """What a local `$ref` lands on in `root`, read the way the `referencing`
    library reads it (`Resolver.lookup`, `Resource.pointer`), or _NOWHERE when it
    lands on nothing (a missing key, an index out of range, an anchor, which the
    cleaning removes). The library resolves every `$ref` of a cleaned schema
    against its root, since cleaning leaves no `$id` it could change the base by."""
    fragment = ref[1:] if ref.startswith("#") else ""
    if not fragment:
        return root
    if not fragment.startswith("/"):
        return _NOWHERE
    node = root
    for segment in unquote(fragment[1:]).split("/"):
        if isinstance(node, (list, str)):
            try:
                node = node[int(segment)]
            except (ValueError, IndexError):
                return _NOWHERE
        elif isinstance(node, dict):
            key = segment.replace("~1", "/").replace("~0", "~")
            if key not in node:
                return _NOWHERE
            node = node[key]
        else:
            return _NOWHERE
    return node


def _clean_published_schema(schema: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The cleaning walk of `_sanitize_published_schema`, by JSON Schema position.

    The schemas the library can enter are the root, every subschema a keyword of
    `_SUBSCHEMA_VALUE_KEYWORDS`, `_SUBSCHEMA_LIST_KEYWORDS`, or
    `_SUBSCHEMA_MAP_KEYWORDS` holds, and every value a `$ref` of one of them lands
    on (wherever it sits, `$defs` or a key HERD does not know), and so on from
    each. In each of those, and only there, a `$ref` that is not local refuses the
    whole schema and a keyword of `_BASE_URI_KEYWORDS` is dropped. A key that is a
    NAME (a property called `$id` or `$ref` under `properties`) and a value that is
    data (a `const`, an `enum` item, a `default`) is kept as it is: the library
    never reads data as a schema unless a `$ref` lands on it, and then it is one
    of the schemas cleaned here.

    Returns the cleaned copy and the schemas (objects) in it the library can enter.
    """
    cleaned = _copy_json(schema)
    schemas: list[dict[str, Any]] = []
    seen: set[int] = set()
    pending: list[Any] = [cleaned]
    while pending:
        node = pending.pop()
        if not isinstance(node, dict) or id(node) in seen:
            continue
        seen.add(id(node))
        schemas.append(node)
        for key in list(node):
            value = node[key]
            if key == "$ref":
                if not _is_local_ref(value):
                    raise PublishedSchemaError(
                        "published schema uses a non-local $ref; remote references are forbidden"
                    )
                target = _pointer_target(cleaned, value)
                if target is not _NOWHERE:
                    pending.append(target)
            elif key in _BASE_URI_KEYWORDS:
                del node[key]
            elif key in _SUBSCHEMA_VALUE_KEYWORDS:
                pending.append(value)
            elif key in _SUBSCHEMA_LIST_KEYWORDS and isinstance(value, list):
                pending.extend(value)
            elif key in _SUBSCHEMA_MAP_KEYWORDS and isinstance(value, dict):
                pending.extend(value.values())
    return cleaned, schemas


# --- Judging a published schema within a fixed budget of steps -----------------
#
# The registry's schemas are judged by the same judgment, within the same budget
# (`_registry_best_match`, CFG-SCHEMA-17): what follows about a judgment holds for them,
# but for the engine that matches their pattern (`_registry_pattern`), and they are not
# read first, since HERD wrote them.
#
# A published schema is a program a driver wrote, and the schema library runs it
# against a config inside the inventory and execution processes. One call of
# `validate_device_config_with_schema` is a read of the schema, a judgment, the
# release of the errors the judgment made, and the refusal text, and each is
# bounded. The read is bounded by the structural bounds above, the one instruction
# count of its patterns (PATTERN_INSTRUCTION_LIMIT), and its own processor-time
# ceiling (PUBLISHED_SCHEMA_READ_CPU_SECONDS): it reads the processor time of its
# thread (`_read_cpu_clock`) after the cleaning, after each pattern it compiles, and
# after the schema check, and refuses at the first reading past the ceiling
# (`_read_published_uncached`, READ_CEILING_TEXT), a refusal memoized like any other
# (a text read again after the memo has dropped it is read, and timed, again).
# The library's check of the schema against the draft 2020-12 meta-schemas
# (`check_schema`) runs once per read, after the cleaning and the compiles: the read's
# clock is read before it and, when it passes, after it, and inside it only after each pattern it
# compiles that the read had not compiled already (`_schema_check_formats`; a reading
# there past the ceiling ends the check and the read with READ_CEILING_TEXT); between
# two of those readings the check is not interrupted, and its work is bounded by the
# structural bounds of CFG-SCHEMA-16 (the JSON text, objects, values, array, string,
# nesting, and pattern bounds, `_structural_problem`).
# The judgment is bounded by three lines. The first is the structural bounds: the
# schema is read only when it is within them, so every keyword value, pattern,
# reference, number, and string of the schema is small. The second is the step
# budget: the published path runs the schema with `_PublishedValidator`, a draft
# 2020-12 validator that counts its work in steps and stops at
# PUBLISHED_SCHEMA_STEP_BUDGET; a pattern match is priced before it runs, and one
# priced over PATTERN_MATCH_STEP_CAP ends the judgment unrun; the errors the
# judgment makes are counted too, and it stops past PUBLISHED_SCHEMA_MAX_ERRORS of
# them (`_made`). The count is deterministic: the same schema and config spend the
# same steps on any host. The third does not depend on the count being complete:
# every _CLOCK_CHECK_STEPS steps the judgment reads the processor time of its thread
# (`_cpu_clock`) and stops once PUBLISHED_SCHEMA_CPU_SECONDS have passed since it
# began; it also reads it after each pattern's first use in the judgment
# (`_counted_match`) and, counting no step, in its walks over a config value: every
# _CLOCK_CHECK_STEPS `true` subschemas entered (`_enter_true`) or entries of a loop
# over members (`_clocked`), and every _WORK_PER_CLOCK_READ units of a walk of a
# whole value: weighing it (`_weight`), and ordering and comparing the items of
# `uniqueItems` (`_order`, `_equal`, `_unique`). A clock that is read only between
# pieces of work cannot stop one that is already running, so a judgment ends by the
# ceiling plus the longest stretch between two readings, and a read by the work
# before its first reading plus its ceiling plus the longest stretch between two of
# its readings plus the work after its last; each piece of work in a stretch is held
# small by the bounds here (the structural bounds, the step budget, the cap on one
# match, the cap on errors, the route's limit on a config).
# What a step is:
#
# - entering a subschema costs 1 step (the library sets up a validator and a
#   resolver for it), wherever the library enters one (`iter_errors`, `descend`);
#   entering `true` costs no step, and entering `false` costs 1 step and yields an
#   error whose message is fixed text (`_false_error`);
# - every keyword the library evaluates costs 1 step, plus 1 per entry of its
#   value when that value is a list or an object (`anyOf`'s subschemas,
#   `properties`' names, `required`'s names), plus 1 per entry of the config
#   value it judges when that is a list or an object; `const`, `enum`, and
#   `dependentRequired` cost the weight of their value (`_weight`) instead, and
#   `uniqueItems: true` the config list's length times its weight instead, charged
#   before its comparisons run;
# - a `$ref` costs 1 step, plus 1 per _CHARS_PER_STEP characters of the
#   reference, plus 1 per pointer segment once percent-decoded and 1 per
#   _SEGMENT_PAIRS_PER_STEP of the segment count squared (`_ref_steps`), where the
#   validator follows it and where the `unevaluated*` walks below do;
# - every error costs 1 step each time it passes a keyword on its way up; where a
#   keyword makes it, it also costs the weight of the config value it judged and
#   the weight of the keyword's value in the schema (the two values the library's
#   message for it can show); where `properties`,
#   `patternProperties`, or `additionalProperties` passes it up from a member of the
#   config object, 1 more per _CHARS_PER_STEP characters of that member's key, which
#   starts the error's path (`best_match` compares paths);
# - every pattern match costs _MATCH_BASE_STEPS (4) steps plus 1 per
#   _MATCH_UNITS_PER_STEP units of work, a match being (1 + the text's UTF-8 bytes)
#   times the instructions of the pattern's compiled RE2 program (`programsize`)
#   units, the bound on RE2's work for that match, so an empty text still pays for
#   the program; a match is priced and charged before it runs, and one priced over
#   PATTERN_MATCH_STEP_CAP never runs;
# - the walks `unevaluatedProperties` and `unevaluatedItems` make cost 1 step per
#   schema they visit, plus the entries of the config value and of the lists they
#   iterate there (`prefixItems` included).
#
# A value's weight is 1 per JSON value in it, plus 1 per _CHARS_PER_STEP characters
# of each string and each object key in it, plus, for each integer, 1 per
# _INTEGER_BITS_PER_STEP bits and 1 per _INTEGER_BITS_SQUARED_PER_STEP of its bit
# length squared (a message writes an integer in decimal, which takes time that
# grows with the square of its length).
#
# Each error's message and arguments are dropped as the error is counted
# (`_errors_counted`), so what a judgment keeps is its error objects, at most
# PUBLISHED_SCHEMA_MAX_ERRORS of them, and no written-out config value. An error
# made by a keyword, a `false` subschema's error, and each error `contains` yields
# count toward that cap, those dropped at once included (`_made`). The links
# between an `anyOf` or `oneOf` error and the errors it holds are undone before the
# call returns or raises (`_release_errors`; the error the refusal text reads is
# first given its whole path, `_detached`), so nothing the judgment made is held
# after the call.
#
# Work not counted in steps: the read, once per schema text and memoized
# (`_sanitize_published_schema`), held by its own ceiling; the scan of a schema's
# keys, once per schema per judgment (`_published_keywords_of`), linear in the
# schema; compiling a pattern again in a judgment when the compiled-pattern cache has
# dropped it, at most once per pattern per judgment, followed by a reading of the
# clock; the message a keyword left to the library writes before its error is charged
# (at most one number of the config, or a part of the schema; the keywords of HERD's
# own write none); the release of the errors, at most
# PUBLISHED_SCHEMA_MAX_ERRORS of them; and the refusal text, which matches no pattern
# (the fields `additionalProperties: false` refused travel on its error,
# `_FieldsRefused`), shows at most 16 path parts and 10 field names, and masks each
# field name it shows (`config_redaction.redact_command_text`), in time linear in
# the name, so in all at most linear in the config's keys.
#
# Patterns are matched with RE2 (google-re2), whose work is linear in the text it
# reads; Python's `re` never compiles or matches a published pattern, the schema
# check included (its `regex` format compiles with RE2 through the read's count,
# `_ReadPatterns`). RE2 is asked only whether a pattern matches (`never_capture`),
# and each program may use at most _RE2_MAX_MEM bytes; programs are compiled without
# the RE2 module's own cache, so at most _PATTERN_CACHE_ENTRIES are held. RE2 does
# not accept every pattern Python's `re` accepts (no backreferences, no lookaround,
# no possessive or atomic groups, no `\Z`, no `(?#...)` comment, no `\uXXXX`
# escape, a repetition count of at most 1000), and accepts some it does not
# (`\p{Greek}`, a count too large to hold, which RE2 reads as literal text); where
# both accept a pattern they can disagree: in RE2 `$` matches only at the end of the
# text; `\d`, `\w`, and `\b` are ASCII only, and `\s` is only tab, newline, form
# feed, carriage return, and space (ECMA-262's `\s` also takes the vertical tab, the
# no-break space, and the other Unicode spaces and line separators), so a negated
# class such as `\S` or `[^\s]` matches more than it does in Python's `re`;
# `[[:alnum:]]` is a POSIX class in RE2 and in Python's `re` a set of literal
# characters followed by a literal `]`; and `{,n}` is literal text in RE2 and a
# repetition in Python's `re`. A config string holding a lone surrogate cannot be
# matched by RE2: the schema then cannot judge that config.
#
# The bounds of one call, from what holds rather than from a price per step (the
# processor time of a step varies; the time bounds are the two ceilings): the read
# ends by the work before its first reading (the structural walk and the JSON text)
# plus PUBLISHED_SCHEMA_READ_CPU_SECONDS plus the longest stretch between two of its
# readings plus the work after its last (the cleaned text read back); the judgment
# ends by PUBLISHED_SCHEMA_CPU_SECONDS plus the longest stretch between two of its
# readings; then come the release of the errors it made and the refusal text, which
# read no clock. Measured on 2026-12-11 on the development host, processor time of
# the calling thread, pinned to one core, quiet and with the other thread of that
# core busy, within the structural bounds (measurements with their conditions, not
# guarantees): the read's three parts outside its ceiling (the work before its first
# reading, its longest stretch, and the work after its last) together under 1
# second, stated at six times the most measured or more, so a read ends within 2
# seconds; and, each stated at one and a half times the most any measurement found
# or more, the judgment's longest stretch under 0.25 seconds, so a judgment ends
# within 2.25 seconds; the release of up to PUBLISHED_SCHEMA_MAX_ERRORS errors under
# 0.05 seconds; and the refusal text under 0.2 seconds; so one call ends within 4.5
# seconds of processor time, the sum of these. Typical for the measured schemas, not
# bounds: the FRR management driver's schema (`drivers/frr_mgmt`) judges its largest
# config (100 commands of 512 characters) in 819 steps and refuses 100 commands of
# 513 characters in 2,119; the registry's schemas, judged the same way, take 35
# steps (Management, every field at its longest), 3,020 (Layer 2, 200 assignments
# and a 500-character description), and 4,778 (Layer 3, 50 interfaces and 50
# routes with every field set), the configs of
# `test_the_stated_step_counts_of_the_driver_and_registry_schemas`. Five
# vendor-style switch schemas of under 1 to 7 KB judged configs near the 256 KiB body
# (step counts, the same on any host): three judge their largest configs in 227,617
# to 308,571 steps, at least 1.29 times inside the budget, making at most 3,834
# errors; a command-list schema judges a 56 KB config in 247,966 steps and sends its
# configs past about 90 KB to the registry, and so does a schema choosing among
# three interface kinds with `oneOf` for its largest config (527,419 steps). `const`
# and `enum` compare a config value with the library's `equal`; an `enum` of the
# most items the values bound leaves is charged its weight, about 2,000 steps, each
# time it judges a value, before the comparison runs. Memory, measured and stated as
# the times above: one judgment's peak, the error objects it keeps, under 80 MiB, and
# none of those objects is held after the call (`_release_errors`); the
# compiled-pattern cache holds at most _PATTERN_CACHE_ENTRIES programs, each with up
# to _RE2_MAX_MEM of RE2's working memory plus the program itself; and the read memo
# holds at most 64 schema texts of at most PUBLISHED_SCHEMA_MAX_BYTES each with their
# cleaned forms.
PUBLISHED_SCHEMA_STEP_BUDGET = 400_000
PUBLISHED_SCHEMA_CPU_SECONDS = 2.0
PUBLISHED_SCHEMA_READ_CPU_SECONDS = 1.0
PATTERN_MATCH_STEP_CAP = 32_768
_CLOCK_CHECK_STEPS = 256
PATTERN_INSTRUCTION_LIMIT = 20_000
_CHARS_PER_STEP = 64
_SEGMENT_PAIRS_PER_STEP = 128
_INTEGER_BITS_PER_STEP = 256
_INTEGER_BITS_SQUARED_PER_STEP = 1 << 20
_MATCH_BASE_STEPS = 4
_MATCH_UNITS_PER_STEP = 256
PUBLISHED_SCHEMA_MAX_ERRORS = 16_384
_RE2_MAX_MEM = 1 << 20
_PATTERN_CACHE_ENTRIES = 64
_WORK_PER_CLOCK_READ = 4096

# The RE2 module's pattern class, which `re2.compile` builds through the module's own
# cache. Read here, so an installed google-re2 without it fails at import.
_RE2_PATTERN_CLASS: Callable[[str, Any], Any] = re2._Regexp
_RE2_OPTIONS = re2.Options()
_RE2_OPTIONS.log_errors = False
_RE2_OPTIONS.never_capture = True
_RE2_OPTIONS.max_mem = _RE2_MAX_MEM

PATTERNS_PAST_THE_LIMIT = (
    f"published schema's patterns compile to more than {PATTERN_INSTRUCTION_LIMIT} instructions"
)
READ_CEILING_TEXT = (
    "published schema could not be read within "
    f"{round(PUBLISHED_SCHEMA_READ_CPU_SECONDS * 1000)} milliseconds of processor time"
)


@functools.lru_cache(maxsize=_PATTERN_CACHE_ENTRIES)
def _published_pattern(pattern: str) -> Any:
    """A published pattern compiled with RE2 (raises when RE2 cannot compile it).

    Built with the RE2 module's pattern class directly, not `re2.compile`, whose own
    cache would keep up to 128 more programs: this cache, at most
    _PATTERN_CACHE_ENTRIES programs, is the only one that holds a published
    pattern."""
    return _RE2_PATTERN_CLASS(pattern, _RE2_OPTIONS)


class _RegistryPattern(NamedTuple):
    """A pattern of a registry schema as a judgment uses one: `search` is Python's `re`,
    whose meaning the registry's patterns are written in, and `programsize` the size of
    the same pattern's RE2 program, so a match is priced, and held to
    PATTERN_MATCH_STEP_CAP, as a published pattern's is."""

    search: Callable[[str], Any]
    programsize: int


@functools.lru_cache(maxsize=_PATTERN_CACHE_ENTRIES)
def _registry_pattern(pattern: str) -> _RegistryPattern:
    """A registry pattern compiled. HERD wrote each one, and each is matched in time
    linear in the text (`test_the_registrys_patterns_are_the_ones_known_to_be_linear`):
    the price of a match is no bound on a pattern that backtracks. Python's `re` is kept
    because the two engines differ: `$` also matches before a final newline there, and a
    text holding a lone surrogate can be matched."""
    return _RegistryPattern(
        re.compile(pattern).search, _RE2_PATTERN_CLASS(pattern, _RE2_OPTIONS).programsize
    )


class _StepBudgetSpent(Exception):
    """A judgment spent its step budget, or a step was counted outside a judgment."""


class _CpuCeilingPassed(_StepBudgetSpent):
    """A judgment used more processor time than PUBLISHED_SCHEMA_CPU_SECONDS."""


class _MatchPastTheCap(_StepBudgetSpent):
    """One pattern match would cost more than PATTERN_MATCH_STEP_CAP steps."""


class _ErrorsPastTheCap(_StepBudgetSpent):
    """A judgment made more than PUBLISHED_SCHEMA_MAX_ERRORS errors."""


def _published_search(pattern: str, text: str) -> bool:
    """Whether `pattern` matches anywhere in `text`, by RE2, uncounted: only the
    refusal text of an error made outside the published validator uses it."""
    return _published_pattern(pattern).search(text) is not None


# The processor time of the calling thread, read by every judgment (`_cpu_clock`)
# and by every read of a schema text (`_read_cpu_clock`): each runs on one thread,
# and a busy host does not add to it.
_cpu_clock: Callable[[], float] = time.thread_time
_read_cpu_clock: Callable[[], float] = time.thread_time


class _Judgment:
    """The steps one judgment may spend and has spent, when it next reads its clock,
    the clock reading past which it stops, how many `true` subschemas it has entered
    since `_enter_true` last read the clock, its memo of each schema's keywords, what
    compiles its patterns (`compile_pattern`) and those it has compiled, the errors it
    has made, and those of them that hold other errors (`parents`, whose
    links `_release_errors` undoes once the call is done with them)."""

    __slots__ = (
        "clock",
        "compile_pattern",
        "deadline",
        "errors",
        "keywords",
        "limit",
        "next_check",
        "parents",
        "patterns",
        "spent",
        "trues",
    )

    def __init__(
        self,
        limit: int,
        clock: Callable[[], float],
        cpu_seconds: float,
        parents: list[Any],
        compile_pattern: Callable[[str], Any] | None = None,
    ) -> None:
        self.limit = limit
        self.spent = 0
        self.clock = clock
        self.deadline = clock() + cpu_seconds
        self.next_check = _CLOCK_CHECK_STEPS
        self.trues = 0
        self.keywords: dict[int, tuple[Any, list[tuple[str, Any]]]] = {}
        self.compile_pattern = compile_pattern or _published_pattern
        self.patterns: dict[str, Any] = {}
        self.errors = 0
        self.parents = parents


_JUDGMENT: contextvars.ContextVar[_Judgment | None] = contextvars.ContextVar(
    "herd_published_schema_judgment", default=None
)


def _spend(steps: int) -> None:
    """Count `steps`; past the budget, or (read every _CLOCK_CHECK_STEPS steps) past
    the judgment's processor-time ceiling, the judgment stops."""
    judgment = _JUDGMENT.get()
    if judgment is None:
        # The published validator outside a judgment: refuse, never run uncounted.
        raise _StepBudgetSpent
    judgment.spent += steps
    if judgment.spent > judgment.limit:
        raise _StepBudgetSpent
    if judgment.spent >= judgment.next_check:
        judgment.next_check = judgment.spent + _CLOCK_CHECK_STEPS
        if judgment.clock() > judgment.deadline:
            raise _CpuCeilingPassed


def _read_clock() -> None:
    """Read the judgment's processor-time clock between charges, counting no step:
    inside a loop over the members of a value (`_clocked`, `_weight`, `_equal`,
    `_order`, `_unique`), as `true` subschemas are entered (`_enter_true`), and after a
    pattern's first use in the judgment (`_counted_match`); past the ceiling the
    judgment stops."""
    judgment = _JUDGMENT.get()
    if judgment is None:
        raise _StepBudgetSpent
    if judgment.clock() > judgment.deadline:
        raise _CpuCeilingPassed


def _clocked(members: Iterable[Any]) -> Iterator[Any]:
    """`members`, with the clock read after every _CLOCK_CHECK_STEPS of them: for a
    loop whose length was charged before it runs and whose turns charge nothing."""
    for count, member in enumerate(members, 1):
        yield member
        if not count % _CLOCK_CHECK_STEPS:
            _read_clock()


def _enter_true() -> None:
    """Entering a `true` subschema, which costs no step: the clock is read at every
    _CLOCK_CHECK_STEPS of them the judgment enters."""
    judgment = _JUDGMENT.get()
    if judgment is None:
        raise _StepBudgetSpent
    judgment.trues += 1
    if judgment.trues >= _CLOCK_CHECK_STEPS:
        judgment.trues = 0
        _read_clock()


def _made(error: Any) -> None:
    """Count an error the judgment has made; past PUBLISHED_SCHEMA_MAX_ERRORS the
    judgment stops. An error that holds others (an `anyOf` or `oneOf` error, whose
    held errors point back at it) is kept on the judgment's `parents` first, so the
    error that passes the cap is released with the rest."""
    judgment = _JUDGMENT.get()
    if judgment is None:
        raise _StepBudgetSpent
    if error.context:
        judgment.parents.append(error)
    judgment.errors += 1
    if judgment.errors > PUBLISHED_SCHEMA_MAX_ERRORS:
        raise _ErrorsPastTheCap


def _release_errors(parents: list[Any]) -> None:
    """Undo the links between the errors a judgment made that hold others and the
    errors they hold, so none of them is kept past the call by those links."""
    for parent in parents:
        for held in parent.context:
            held.parent = None
        parent.context = []
    parents.clear()


def _detached(error: Any) -> Any:
    """`error` standing alone: its paths from the top of the config and the schema
    in place of its paths from the error holding it, and no link to that error, so
    the refusal text reads the same paths after `_release_errors`."""
    path = deque(error.absolute_path)
    schema_path = deque(error.absolute_schema_path)
    error.path = error.relative_path = path
    error.schema_path = error.relative_schema_path = schema_path
    error.parent = None
    return error


def _counted_match(pattern: str, text: str) -> bool:
    judgment = _JUDGMENT.get()
    if judgment is None:
        raise _StepBudgetSpent
    # Each pattern is compiled at most once per judgment, whatever the shared
    # cache holds; reading the schema held their programs to the limit. The clock is
    # read after each pattern's first use in the judgment, which compiles it when the
    # cache has dropped it.
    compiled = judgment.patterns.get(pattern)
    if compiled is None:
        compiled = judgment.patterns[pattern] = judgment.compile_pattern(pattern)
        _read_clock()
    units = (1 + len(text.encode("utf-8", "surrogatepass"))) * compiled.programsize
    steps = _MATCH_BASE_STEPS + units // _MATCH_UNITS_PER_STEP
    # Priced and charged before RE2 runs: a match past the cap ends the judgment
    # unrun, as a spent budget does.
    if steps > PATTERN_MATCH_STEP_CAP:
        raise _MatchPastTheCap
    _spend(steps)
    return compiled.search(text) is not None


def _weight(value: Any) -> int:
    """1 per JSON value in `value` (itself, each list item, each object member's
    value), plus 1 per _CHARS_PER_STEP characters of each string and each object
    key in it, plus, for each integer in it, 1 per _INTEGER_BITS_PER_STEP bits and 1
    per _INTEGER_BITS_SQUARED_PER_STEP of its bit length squared (writing an integer
    in decimal, as a message does, takes time that grows with the square of its
    length). The clock is read after every _WORK_PER_CLOCK_READ values and keys."""
    total = 0
    walked = 0
    stack = [value]
    while stack:
        node = stack.pop()
        total += 1
        walked += 1
        if not walked % _WORK_PER_CLOCK_READ:
            _read_clock()
        if isinstance(node, str):
            total += len(node) // _CHARS_PER_STEP
        elif isinstance(node, bool):
            pass
        elif isinstance(node, int):
            bits = node.bit_length()
            total += bits // _INTEGER_BITS_PER_STEP + bits * bits // _INTEGER_BITS_SQUARED_PER_STEP
        elif isinstance(node, dict):
            for key, member in node.items():
                if isinstance(key, str):
                    total += len(key) // _CHARS_PER_STEP
                stack.append(member)
                walked += 1
                if not walked % _WORK_PER_CLOCK_READ:
                    _read_clock()
        elif isinstance(node, list):
            stack.extend(node)
    return total


def _entries(value: Any) -> int:
    return len(value) if isinstance(value, (dict, list)) else 0


def _keyword_steps(keyword: str, value: Any, instance: Any) -> int:
    steps = 1
    if keyword in ("const", "enum", "dependentRequired"):
        steps += _weight(value)
    else:
        steps += _entries(value)
    if keyword == "uniqueItems" and value and isinstance(instance, list):
        steps += len(instance) * _weight(instance)
    else:
        steps += _entries(instance)
    return steps


# A ValidationError's `validator` before the library sets it: an error that still
# has it was made by the keyword it comes out of.
_UNSET = jsonschema.ValidationError("").validator


# The keywords that judge a member of a config object under its key: the library puts
# the key at the front of the path of each error that comes up from the member, and
# `best_match` compares those paths.
_KEYED_KEYWORDS = frozenset({"additionalProperties", "patternProperties", "properties"})
# The keywords that yield only errors they make themselves, some of them naming
# another keyword (`contains` judges its items with `is_valid`, and its errors for
# `minContains` and `maxContains` name those): each such error counts as made.
_KEYWORDS_MAKING_EVERY_ERROR = frozenset({"contains"})


def _errors_counted(
    errors: Iterable[Any], value: Any, instance: Any, *, keyed: bool, makes_all: bool
) -> Iterator[Any]:
    for error in errors:
        if error.validator is _UNSET:
            # Made by this keyword: its message can show the config value and the
            # keyword's value in the schema.
            _made(error)
            _spend(1 + _weight(instance) + _weight(value))
        elif keyed and error.path and isinstance(error.path[0], str):
            # Made below, under a member's key, which its path now starts with.
            _spend(1 + len(error.path[0]) // _CHARS_PER_STEP)
        else:
            # Made below this keyword, or a `false` subschema's (`_false_error`), or,
            # for a keyword that makes every error it yields (`contains`, whose
            # `minContains` and `maxContains` errors name those keywords), made here.
            if makes_all:
                _made(error)
            _spend(1)
        # The message, which can hold a written-out config value, is dropped as soon
        # as the error is counted: nothing HERD builds reads it (the refusal text is
        # made from the error's keyword, path, and schema), so what a judgment keeps
        # does not grow with the values its messages would show.
        error.message = ""
        error.args = ()
        yield error


def _counted(keyword: str, implementation: Callable[..., Any]) -> Callable[..., Any]:
    keyed = keyword in _KEYED_KEYWORDS
    makes_all = keyword in _KEYWORDS_MAKING_EVERY_ERROR

    def evaluate(validator: Any, value: Any, instance: Any, schema: Any) -> Any:
        _spend(_keyword_steps(keyword, value, instance))
        return _errors_counted(
            implementation(validator, value, instance, schema),
            value,
            instance,
            keyed=keyed,
            makes_all=makes_all,
        )

    evaluate.__name__ = f"counted_{implementation.__name__}"
    return evaluate


def _ref_steps(ref: Any) -> int:
    """A `$ref`: 1 step, plus 1 per _CHARS_PER_STEP characters of the reference (the
    reference library decodes the whole string), plus 1 per pointer segment once
    percent-decoded (`%2F` separates segments too) and 1 per _SEGMENT_PAIRS_PER_STEP
    of the segment count squared: the library steps into each segment, and at each
    one rereads the segments before it while they are keywords."""
    if not isinstance(ref, str):
        return 1
    segments = unquote(ref).count("/")
    return (
        1 + len(ref) // _CHARS_PER_STEP + segments + segments * segments // _SEGMENT_PAIRS_PER_STEP
    )


def _ref(validator: Any, ref: Any, instance: Any, schema: Any) -> Iterator[Any]:
    """`$ref`, counted in one generator (the library's own adds a frame per hop)."""
    _spend(_ref_steps(ref))
    for error in validator._validate_reference(ref=ref, instance=instance):
        _spend(1)
        yield error


def _equal(one: Any, two: Any, walked: Iterator[int]) -> bool:
    """jsonschema 4.26's `equal` (jsonschema/_utils.py, with its `_sequence_equal` and
    `_mapping_equal`) over JSON values, with the clock read after every
    _WORK_PER_CLOCK_READ members it walks, at whatever depth: `walked` counts them,
    from 1, across every call it is passed to."""
    if one is two:
        return True
    if isinstance(one, list) and isinstance(two, list):
        if len(one) != len(two):
            return False
        for earlier, later in zip(one, two, strict=True):
            if not next(walked) % _WORK_PER_CLOCK_READ:
                _read_clock()
            if not _equal(earlier, later, walked):
                return False
        return True
    if isinstance(one, dict) and isinstance(two, dict):
        if len(one) != len(two):
            return False
        for key, member in one.items():
            if not next(walked) % _WORK_PER_CLOCK_READ:
                _read_clock()
            if key not in two or not _equal(member, two[key], walked):
                return False
        return True
    unbool = jsonschema._utils.unbool
    return unbool(one) == unbool(two)


def _order(one: list[Any], two: list[Any], walked: Iterator[int]) -> int:
    """How Python orders two lists: negative when `one < two`, 0 when they are equal,
    positive otherwise, and TypeError when the first members that differ have no order.
    One pass over the members of the lists, at whatever depth, with the clock read
    after every _WORK_PER_CLOCK_READ of them (`walked`, as in `_equal`); any other
    member, an object included, is compared by Python in one step."""
    for earlier, later in zip(one, two, strict=False):
        if not next(walked) % _WORK_PER_CLOCK_READ:
            _read_clock()
        if isinstance(earlier, list) and isinstance(later, list):
            order = _order(earlier, later, walked)
            if order:
                return order
        elif earlier is not later and earlier != later:
            return -1 if earlier < later else 1
    return len(one) - len(two)


def _in_order(items: list[Any]) -> list[Any]:
    """`sorted(items)`, with the clock read while it orders lists (`_order`); items
    that are not lists are compared by Python itself."""
    if not any(isinstance(item, list) for item in items):
        return sorted(items)
    walked = itertools.count(1)

    def compare(one: Any, two: Any) -> int:
        if isinstance(one, list) and isinstance(two, list):
            return _order(one, two, walked)
        return -1 if one < two else 1

    return sorted(items, key=functools.cmp_to_key(compare))


def _unique(items: list[Any]) -> bool:
    """jsonschema 4.26's `uniq` (jsonschema/_utils.py, with its `equal` and
    `unbool`), with the clock read while it sorts (`_in_order`) and while it compares.
    Items that sort are compared with the next in order, and the clock is read after
    every _WORK_PER_CLOCK_READ members those comparisons walk, all of them together
    (`_equal`). Items that do not sort are compared pair by pair, and it is read every
    _WORK_PER_CLOCK_READ units of work, a comparison being the weight of the later item
    (`_weight`) units, and after every _WORK_PER_CLOCK_READ members one comparison
    walks. Its steps are charged before it runs (`uniqueItems: true` costs the list's
    length times its weight)."""
    unbool = jsonschema._utils.unbool
    try:
        ordered = _in_order([unbool(item) for item in items])
        walked = itertools.count(1)
        for earlier, later in itertools.pairwise(ordered):
            if _equal(earlier, later, walked):
                return False
    except (NotImplementedError, TypeError):
        seen: list[Any] = []
        work = 0
        for item in items:
            item = unbool(item)
            weight = _weight(item)
            for earlier in seen:
                if _equal(earlier, item, itertools.count(1)):
                    return False
                work += weight
                if work >= _WORK_PER_CLOCK_READ:
                    work = 0
                    _read_clock()
            seen.append(item)
    return True


# The keywords below, down to `_items`, judge as jsonschema 4.26's own
# (jsonschema/_keywords.py) and write no message, since `_errors_counted` drops every
# message; `test_published_schema_budget.py` holds them to the library's errors. The
# keywords left to the library write at most one number of the config, or a part of
# the schema, into theirs.
def _error() -> jsonschema.ValidationError:
    """An error with no message, as every keyword of HERD's own makes it."""
    return jsonschema.ValidationError("")


def _unique_items(validator: Any, unique: Any, instance: Any, schema: Any) -> Iterator[Any]:
    if unique and validator.is_type(instance, "array") and not _unique(instance):
        yield _error()


def _pattern(validator: Any, patrn: Any, instance: Any, schema: Any) -> Iterator[Any]:
    if validator.is_type(instance, "string") and not _counted_match(patrn, instance):
        yield _error()


def _length_bound(judged: str, refuses: Callable[[int, Any], bool]) -> Callable[..., Any]:
    """A keyword that bounds the length of a value of the type `judged`."""

    def length_bound(validator: Any, bound: Any, instance: Any, schema: Any) -> Iterator[Any]:
        if validator.is_type(instance, judged) and refuses(len(instance), bound):
            yield _error()

    return length_bound


def _type(validator: Any, types: Any, instance: Any, schema: Any) -> Iterator[Any]:
    named = [types] if isinstance(types, str) else types
    if not any(validator.is_type(instance, name) for name in named):
        yield _error()


def _enum(validator: Any, enums: Any, instance: Any, schema: Any) -> Iterator[Any]:
    # The library's `equal` walks no further than the schema's value.
    if not any(jsonschema._utils.equal(each, instance) for each in enums):
        yield _error()


def _not(validator: Any, not_schema: Any, instance: Any, schema: Any) -> Iterator[Any]:
    if validator.evolve(schema=not_schema).is_valid(instance):
        yield _error()


def _any_of(validator: Any, any_of: Any, instance: Any, schema: Any) -> Iterator[Any]:
    held: list[Any] = []
    for index, subschema in enumerate(any_of):
        errors = list(validator.descend(instance, subschema, schema_path=index))
        if not errors:
            return
        held.extend(errors)
    yield jsonschema.ValidationError("", context=held)


def _one_of(validator: Any, one_of: Any, instance: Any, schema: Any) -> Iterator[Any]:
    subschemas = enumerate(one_of)
    held: list[Any] = []
    for index, subschema in subschemas:
        errors = list(validator.descend(instance, subschema, schema_path=index))
        if not errors:
            break
        held.extend(errors)
    else:
        yield jsonschema.ValidationError("", context=held)
    # Every subschema after the first that takes the value is judged, as in the library.
    more_valid = [
        index
        for index, subschema in subschemas
        if validator.evolve(schema=subschema).is_valid(instance)
    ]
    if more_valid:
        yield _error()


def _contains(validator: Any, contains: Any, instance: Any, schema: Any) -> Iterator[Any]:
    if not validator.is_type(instance, "array"):
        return
    matches = 0
    min_contains = schema.get("minContains", 1)
    max_contains = schema.get("maxContains", len(instance))
    contains_validator = validator.evolve(schema=contains)
    for item in instance:
        if contains_validator.is_valid(item):
            matches += 1
            if matches > max_contains:
                yield jsonschema.ValidationError(
                    "", validator="maxContains", validator_value=max_contains
                )
                return
    if matches < min_contains:
        if matches:
            yield jsonschema.ValidationError(
                "", validator="minContains", validator_value=min_contains
            )
        else:
            yield _error()


def _items(validator: Any, items: Any, instance: Any, schema: Any) -> Iterator[Any]:
    if not validator.is_type(instance, "array"):
        return
    prefix = len(schema.get("prefixItems", []))
    if items is False:
        if len(instance) > prefix:
            yield _error()
        return
    for index in range(prefix, len(instance)):
        yield from validator.descend(instance=instance[index], schema=items, path=index)


def _pattern_properties(
    validator: Any, pattern_properties: Any, instance: Any, schema: Any
) -> Iterator[Any]:
    if not validator.is_type(instance, "object"):
        return
    for pattern, subschema in pattern_properties.items():
        for key, value in instance.items():
            if _counted_match(pattern, key):
                yield from validator.descend(value, subschema, path=key, schema_path=pattern)


def _additional_keys(instance: dict[str, Any], schema: dict[str, Any]) -> Iterator[str]:
    """The keys of `instance` neither `properties` nor `patternProperties` covers."""
    properties = schema.get("properties", {})
    patterns = list(schema.get("patternProperties", {}))
    for key in _clocked(instance):
        if key in properties:
            continue
        if any(_counted_match(pattern, key) for pattern in patterns):
            continue
        yield key


class _FieldsRefused(jsonschema.ValidationError):
    """`additionalProperties: false` refusing fields of a config object, made by the
    published validator: `fields` holds the refused keys in the object's order, as
    the judgment found them (each pattern match counted), so the refusal text names
    them without matching any pattern again (`_disallowed_keys`)."""

    fields: list[Any]


def _additional_properties(
    validator: Any, additional: Any, instance: Any, schema: Any
) -> Iterator[Any]:
    if not validator.is_type(instance, "object"):
        return
    extras = set(_additional_keys(instance, schema))
    if validator.is_type(additional, "object"):
        for extra in extras:
            yield from validator.descend(instance[extra], additional, path=extra)
    elif not additional and extras:
        # The library's message is not written (`_errors_counted` drops every
        # message); the refused keys travel on the error instead.
        error = _FieldsRefused("")
        error.fields = [key for key in _clocked(instance) if key in extras]
        yield error


def _is_valid(errors: Iterator[Any]) -> bool:
    return next(errors, None) is None


def _walk_steps(instance: Any, schema: dict[str, Any], keywords: Iterable[str]) -> int:
    return (
        1
        + _entries(instance)
        + sum(_entries(schema.get(keyword)) for keyword in keywords if keyword in schema)
    )


# The two walks below are jsonschema 4.26's `find_evaluated_property_keys_by_schema`
# and `find_evaluated_item_indexes_by_schema` (jsonschema/_utils.py) with each
# visit counted, the patterns matched by RE2, and no `$dynamicRef` branch (cleaning
# removes every `$dynamicRef`). They are copies because the library's own recurse by
# module name, where no count can reach. `test_published_schema_budget.py` holds
# them to the library's verdicts.
_PROPERTY_WALK_KEYWORDS = ("dependentSchemas", "patternProperties", "allOf", "oneOf", "anyOf")
_ITEM_WALK_KEYWORDS = ("allOf", "oneOf", "anyOf", "prefixItems")


def _evaluated_property_keys(validator: Any, instance: Any, schema: Any) -> list[Any]:
    if validator.is_type(schema, "boolean"):
        _spend(1)
        return []
    _spend(_walk_steps(instance, schema, _PROPERTY_WALK_KEYWORDS))
    evaluated: list[Any] = []

    ref = schema.get("$ref")
    if ref is not None:
        _spend(_ref_steps(ref))
        resolved = validator._resolver.lookup(ref)
        evaluated.extend(
            _evaluated_property_keys(
                validator.evolve(schema=resolved.contents, _resolver=resolved.resolver),
                instance,
                resolved.contents,
            )
        )

    properties = schema.get("properties")
    if validator.is_type(properties, "object"):
        evaluated += properties.keys() & instance.keys()

    for keyword in ("additionalProperties", "unevaluatedProperties"):
        if (subschema := schema.get(keyword)) is None:
            continue
        evaluated += (
            key for key, value in instance.items() if _is_valid(validator.descend(value, subschema))
        )

    if "patternProperties" in schema:
        for key in _clocked(instance):
            for pattern in schema["patternProperties"]:
                if _counted_match(pattern, key):
                    evaluated.append(key)

    if "dependentSchemas" in schema:
        for key, subschema in schema["dependentSchemas"].items():
            if key not in instance:
                continue
            evaluated += _evaluated_property_keys(validator, instance, subschema)

    for keyword in ("allOf", "oneOf", "anyOf"):
        for subschema in schema.get(keyword, []):
            if not _is_valid(validator.descend(instance, subschema)):
                continue
            evaluated += _evaluated_property_keys(validator, instance, subschema)

    if "if" in schema:
        if validator.evolve(schema=schema["if"]).is_valid(instance):
            evaluated += _evaluated_property_keys(validator, instance, schema["if"])
            if "then" in schema:
                evaluated += _evaluated_property_keys(validator, instance, schema["then"])
        elif "else" in schema:
            evaluated += _evaluated_property_keys(validator, instance, schema["else"])

    return evaluated


def _evaluated_item_indexes(validator: Any, instance: Any, schema: Any) -> list[int]:
    if validator.is_type(schema, "boolean"):
        _spend(1)
        return []
    _spend(_walk_steps(instance, schema, _ITEM_WALK_KEYWORDS))
    evaluated: list[int] = []

    if "items" in schema:
        return list(range(len(instance)))

    ref = schema.get("$ref")
    if ref is not None:
        _spend(_ref_steps(ref))
        resolved = validator._resolver.lookup(ref)
        evaluated.extend(
            _evaluated_item_indexes(
                validator.evolve(schema=resolved.contents, _resolver=resolved.resolver),
                instance,
                resolved.contents,
            )
        )

    if "prefixItems" in schema:
        evaluated += list(range(len(schema["prefixItems"])))

    if "if" in schema:
        if validator.evolve(schema=schema["if"]).is_valid(instance):
            evaluated += _evaluated_item_indexes(validator, instance, schema["if"])
            if "then" in schema:
                evaluated += _evaluated_item_indexes(validator, instance, schema["then"])
        elif "else" in schema:
            evaluated += _evaluated_item_indexes(validator, instance, schema["else"])

    for keyword in ("contains", "unevaluatedItems"):
        if keyword in schema:
            for index, item in enumerate(instance):
                if validator.evolve(schema=schema[keyword]).is_valid(item):
                    evaluated.append(index)

    for keyword in ("allOf", "oneOf", "anyOf"):
        for subschema in schema.get(keyword, []):
            if next(validator.descend(instance, subschema), None) is None:
                evaluated += _evaluated_item_indexes(validator, instance, subschema)

    return evaluated


def _unevaluated_properties(
    validator: Any, unevaluated: Any, instance: Any, schema: Any
) -> Iterator[Any]:
    if not validator.is_type(instance, "object"):
        return
    evaluated = set(_clocked(_evaluated_property_keys(validator, instance, schema)))
    refused = False
    for key in _clocked(instance):
        if key not in evaluated:
            # Every error is taken, not only the first: each one is counted.
            for _ in validator.descend(instance[key], unevaluated, path=key, schema_path=key):
                refused = True
    if refused:
        yield _error()


def _unevaluated_items(
    validator: Any, unevaluated: Any, instance: Any, schema: Any
) -> Iterator[Any]:
    if not validator.is_type(instance, "array"):
        return
    evaluated = set(_clocked(_evaluated_item_indexes(validator, instance, schema)))
    if any(index not in evaluated for index in _clocked(range(len(instance)))):
        yield _error()


_DRAFT_2020_12 = jsonschema.Draft202012Validator
_PUBLISHED_KEYWORDS: dict[str, Callable[..., Any]] = {
    keyword: _counted(keyword, implementation)
    for keyword, implementation in {
        **_DRAFT_2020_12.VALIDATORS,
        "pattern": _pattern,
        "patternProperties": _pattern_properties,
        "additionalProperties": _additional_properties,
        "unevaluatedProperties": _unevaluated_properties,
        "unevaluatedItems": _unevaluated_items,
        "uniqueItems": _unique_items,
        "type": _type,
        "enum": _enum,
        "not": _not,
        "anyOf": _any_of,
        "oneOf": _one_of,
        "contains": _contains,
        "items": _items,
        "minItems": _length_bound("array", operator.lt),
        "maxItems": _length_bound("array", operator.gt),
        "minLength": _length_bound("string", operator.lt),
        "maxLength": _length_bound("string", operator.gt),
        "minProperties": _length_bound("object", operator.lt),
        "maxProperties": _length_bound("object", operator.gt),
    }.items()
}
_PUBLISHED_KEYWORDS["$ref"] = _ref


def _published_keywords_of(schema: Any) -> list[tuple[str, Any]]:
    """The keywords of `schema` the published validator evaluates, read once per
    schema per judgment (the library scans a schema's keys each time it enters
    it; here only the first scan is work, and it is linear in the schema)."""
    judgment = _JUDGMENT.get()
    if judgment is None:
        raise _StepBudgetSpent
    entry = judgment.keywords.get(id(schema))
    if entry is None or entry[0] is not schema:
        found = [(key, value) for key, value in schema.items() if key in _PUBLISHED_KEYWORDS]
        entry = (schema, found)
        judgment.keywords[id(schema)] = entry
    return entry[1]


# Draft 2020-12 with every keyword counted and the pattern keywords on RE2. Created
# with no version, so the library never picks it for a schema by its `$schema`.
_PublishedValidator = jsonschema.validators.create(
    meta_schema=_DRAFT_2020_12.META_SCHEMA,
    validators=_PUBLISHED_KEYWORDS,
    type_checker=_DRAFT_2020_12.TYPE_CHECKER,
    format_checker=_DRAFT_2020_12.FORMAT_CHECKER,
    id_of=_DRAFT_2020_12.ID_OF,
    applicable_validators=_published_keywords_of,
)


_FALSE_SCHEMA_TEXT = "False schema does not allow the value"


def _false_error(instance: Any) -> Iterator[Any]:
    """Entering a `false` subschema: 1 step, and the one error the library would
    yield there, with the same keyword (none), value, and schema, but a fixed message
    in place of the library's, which writes the config value out. The ONE place a
    `false` subschema is entered, by both ways the library enters a subschema
    (`iter_errors`, `descend`); like the library's, the error carries no path step.
    The error counts as one the judgment made (`_made`)."""
    _spend(1)
    error = jsonschema.ValidationError(
        _FALSE_SCHEMA_TEXT,
        validator=None,
        validator_value=None,
        instance=instance,
        schema=False,
    )
    _made(error)
    return iter((error,))


_library_iter_errors = _PublishedValidator.iter_errors
_library_descend = _PublishedValidator.descend


def _iter_errors(self: Any, instance: Any, _schema: Any = None) -> Iterator[Any]:
    schema = self.schema if _schema is None else _schema
    if schema is False:
        return _false_error(instance)
    if schema is True:
        _enter_true()
    else:
        # Entering a subschema: the library sets up a validator and a resolver for it.
        _spend(1)
    return _library_iter_errors(self, instance, _schema)


def _descend(
    self: Any,
    instance: Any,
    schema: Any,
    path: Any = None,
    schema_path: Any = None,
    resolver: Any = None,
) -> Iterator[Any]:
    if schema is False:
        return _false_error(instance)
    if schema is True:
        _enter_true()
    else:
        _spend(1)
    return _library_descend(self, instance, schema, path, schema_path, resolver)


# Not generators themselves: each returns the library's own generator (or the one
# error of a `false` subschema), so entering a subschema adds no frame while it is
# walked.
_PublishedValidator.iter_errors = _iter_errors
_PublishedValidator.descend = _descend

# A registry that retrieves nothing: a `$ref` the published schema does not hold
# itself is unresolvable, never fetched (cleaning refuses one already).
_NO_RETRIEVAL: referencing.Registry = referencing.Registry()


def _published_judgment(
    config: dict[str, Any],
    schema: dict[str, Any],
    *,
    budget: int,
    cpu_seconds: float = PUBLISHED_SCHEMA_CPU_SECONDS,
    clock: Callable[[], float] | None = None,
    parents: list[Any] | None = None,
    compile_pattern: Callable[[str], Any] | None = None,
) -> tuple[jsonschema.ValidationError | None, int]:
    """The library's best match for `config` against a cleaned published schema or a
    registry schema, and the steps it spent; raises _StepBudgetSpent past `budget`,
    _ErrorsPastTheCap past PUBLISHED_SCHEMA_MAX_ERRORS errors made, and
    _CpuCeilingPassed once `clock` (the thread's processor time, `_cpu_clock`, unless
    given) has passed `cpu_seconds` since the judgment began, read every
    _CLOCK_CHECK_STEPS steps and in the walks over a config value (`_read_clock`). Both
    the library's walk (`iter_errors`) and the choice among its errors (`best_match`,
    which drives the walk) run inside the one judgment. The errors made that hold others
    are appended to `parents` when it is given, for the caller to release
    (`_release_errors`). The schema's patterns are compiled by `compile_pattern`:
    `_published_pattern` (RE2) unless given, `_registry_pattern` for the registry's."""
    judgment = _Judgment(
        budget,
        clock or _cpu_clock,
        cpu_seconds,
        [] if parents is None else parents,
        compile_pattern,
    )
    token = _JUDGMENT.set(judgment)
    try:
        validator = _PublishedValidator(schema, registry=_NO_RETRIEVAL)
        error = jsonschema.exceptions.best_match(validator.iter_errors(config))
    finally:
        _JUDGMENT.reset(token)
    return error, judgment.spent


# --- Refusal text (issue #1457) -----------------------------------------------
#
# jsonschema's own `message` quotes the part of the submitted config that failed
# (`'<line>' is too long`, `[<the whole list>] is too long`), and a config can
# carry a credential: the FRR management driver's `commands` are free-text vtysh
# lines (`neighbor ... password ...`). Execution stores the refusal on the run
# row and every caller returns it as a 422, so the refusal is built here from
# the error's location and keyword and the schema's own data only, never from
# `error.message` or `error.instance`.
#
# What a refusal may name:
# - the JSON path to the failing part, built from the config's KEYS and list
#   indexes. Keys are names and are shown: each one is masked with
#   `config_redaction.redact_command_text` (a key that reads like a command line
#   keeps nothing after a credential keyword), cut to _MAX_NAME_CHARS, and
#   quoted with `repr` (so a control character or a lone surrogate is written
#   as its escape) unless it is a plain identifier;
# - the failed keyword, as fixed words (`must be at most 512 characters long`).
#   The words call a key a "field" and never use a credential keyword of
#   `config_redaction` (`key`, `secret`, `password`, ...), so execution's second
#   masking pass over the stored refusal leaves a clean refusal unchanged;
# - the schema's numbers (bounds, counts) and JSON type names, which cannot
#   carry free text, and the key names a schema requires or forbids;
# - the schema's free text (an `enum` or `const` value, a `pattern`) only when
#   `show_schema_values` is true, which the registry path sets (HERD wrote that
#   text) and the published-schema path does not (a driver wrote it; a user
#   reads it from `GET /drivers/{id}/config-schema` instead).
#
# A value from the config never appears: not a string, not a number, not an
# item of a list, not a key's value.

_JSON_TYPES = frozenset({"array", "boolean", "integer", "null", "number", "object", "string"})
_PLAIN_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SCHEMA_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
_FORMAT_NAME = re.compile(r"[A-Za-z0-9-]{1,32}")
_MAX_NAME_CHARS = 64
_MAX_PATH_PARTS = 16
_MAX_LISTED = 10
_MAX_SCHEMA_TEXT_CHARS = 128


def _name_text(key: Any) -> str:
    """A key as a refusal shows it: masked, cut, and quoted with `repr`."""
    text = key if isinstance(key, str) else str(key)
    text, _ = redact_command_text(text)
    if len(text) > _MAX_NAME_CHARS:
        text = text[:_MAX_NAME_CHARS] + "..."
    return repr(text)


def _path_text(path: Iterable[Any]) -> str:
    """`commands[0]`, `interfaces[2].zone`, `vlan_assignments['ge-0/0/1']`."""
    parts = list(path)
    if not parts:
        return "the top level"
    out = ""
    for part in parts[:_MAX_PATH_PARTS]:
        if isinstance(part, int) and not isinstance(part, bool):
            out += f"[{part}]"
        elif (
            isinstance(part, str)
            and len(part) <= _MAX_NAME_CHARS
            and _PLAIN_KEY.fullmatch(part)
            and not is_keyword_token(part)
        ):
            # A part that is a credential keyword token (`password`,
            # `auth_password`, `md5_key`) is written quoted (`['password']`,
            # `bgp['auth_password']`), never bare: bare, `bgp.auth_password: ...`
            # reads to the stored-error mask as a credential line (issue #1464).
            # is_keyword_token is the mask's own token rule, so the two agree.
            out += f".{part}" if out else part
        else:
            out += f"[{_name_text(part)}]"
    if len(parts) > _MAX_PATH_PARTS:
        out += "[...]"
    return out


def _names_text(names: list[Any]) -> str:
    shown = ", ".join(_name_text(name) for name in names[:_MAX_LISTED])
    if len(names) > _MAX_LISTED:
        shown += f", and {len(names) - _MAX_LISTED} more"
    return shown


def _is_schema_name(name: Any) -> bool:
    """Whether a field name a published schema defines may be shown: a plain
    name of the kind the registry's own fields have (`vlan_assignments`,
    `next_hop`), with `-` and `.` also allowed, at most _MAX_NAME_CHARS long."""
    return isinstance(name, str) and _SCHEMA_NAME.fullmatch(name) is not None


def _schema_names_text(names: list[Any], show_all: bool) -> str:
    """`the field 'a'`, `the fields 'a', 'b'`, or, for names a published schema
    defines that are not plain, `a required field` or `2 required fields`:
    `the field 'a' and 1 other required field` when some are plain."""
    shown = names if show_all else [n for n in names if _is_schema_name(n)]
    hidden = len(names) - len(shown)
    if not shown:
        return "a required field" if hidden == 1 else f"{hidden} required fields"
    text = f"the {_plural(len(shown), 'field', 'fields')} {_names_text(shown)}"
    if hidden:
        text += f" and {hidden} other required {_plural(hidden, 'field', 'fields')}"
    return text


def _number_text(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return str(value)


def _schema_value_text(value: Any) -> str | None:
    """An `enum` or `const` value from the schema, or None when it is not a
    short scalar (a refusal then names the rule without the value)."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str) and len(value) <= _MAX_SCHEMA_TEXT_CHARS:
        return repr(value)
    return None


def _plural(count: Any, one: str, many: str) -> str:
    return one if count == 1 else many


def _bound_rule(keyword: str, bound: Any) -> str | None:
    """The rule for a keyword whose schema value is a number."""
    number = _number_text(bound)
    if number is None:
        return None
    rules = {
        "minLength": f"must be at least {number} {_plural(bound, 'character', 'characters')} long",
        "maxLength": f"must be at most {number} {_plural(bound, 'character', 'characters')} long",
        "minItems": f"must have at least {number} {_plural(bound, 'item', 'items')}",
        "maxItems": f"must have at most {number} {_plural(bound, 'item', 'items')}",
        "minProperties": f"must have at least {number} {_plural(bound, 'field', 'fields')}",
        "maxProperties": f"must have at most {number} {_plural(bound, 'field', 'fields')}",
        "minimum": f"must be at least {number}",
        "maximum": f"must be at most {number}",
        "exclusiveMinimum": f"must be greater than {number}",
        "exclusiveMaximum": f"must be less than {number}",
        "multipleOf": f"must be a multiple of {number}",
        "minContains": (
            f"must have at least {number} {_plural(bound, 'item', 'items')} "
            "that match the schema's contains rule"
        ),
        "maxContains": (
            f"must have at most {number} {_plural(bound, 'item', 'items')} "
            "that match the schema's contains rule"
        ),
    }
    return rules.get(keyword)


def _disallowed_keys(error: jsonschema.ValidationError, *, published: bool) -> list[Any]:
    """The keys an `additionalProperties: false` refused, in the config object's
    order. An error the published validator made carries them (`_FieldsRefused`), so
    a refusal text matches no pattern, of a published schema or the registry's. Any
    other error's, which only an error made outside that validator reaches (the
    library's own validator's, which the tests compare with), are computed the way a
    validator judges: not in `properties`, matching no `patternProperties`, each pattern
    matched, uncounted, by the engine of its path (RE2 when `published`, Python's `re`
    for the registry's)."""
    if isinstance(error, _FieldsRefused):
        return error.fields
    instance = error.instance
    schema = error.schema if isinstance(error.schema, dict) else {}
    if not isinstance(instance, dict):
        return []
    declared = schema.get("properties") or {}
    patterns = list((schema.get("patternProperties") or {}).keys())
    search: Callable[[str, str], Any] = _published_search if published else re.search
    extras = []
    for key in instance:
        if key in declared:
            continue
        matched = False
        for pattern in patterns:
            try:
                if search(pattern, key):
                    matched = True
                    break
            except (re.error, re2.error, TypeError, UnicodeError):
                continue
        if not matched:
            extras.append(key)
    return extras


def _rule_text(error: jsonschema.ValidationError, *, show_schema_values: bool) -> str:
    """The failed rule in fixed words, from the keyword and the schema only."""
    keyword = error.validator
    expected = error.validator_value

    bound = _bound_rule(keyword, expected) if isinstance(keyword, str) else None
    if bound is not None:
        return bound

    if keyword == "type":
        types = [expected] if isinstance(expected, str) else list(expected or [])
        shown = [t for t in types if isinstance(t, str) and t in _JSON_TYPES]
        if shown:
            return f"must be of type {' or '.join(shown)}"
        return "has the wrong type"
    if keyword == "enum":
        if show_schema_values and isinstance(expected, list) and len(expected) <= _MAX_LISTED:
            values = [_schema_value_text(v) for v in expected]
            if values and all(v is not None for v in values):
                return f"must be one of {', '.join(values)}"
        return "must be one of the values the schema allows"
    if keyword == "const":
        value = _schema_value_text(expected) if show_schema_values else None
        if value is not None:
            return f"must equal {value}"
        return "must equal the value the schema fixes"
    if keyword == "pattern":
        if (
            show_schema_values
            and isinstance(expected, str)
            and len(expected) <= _MAX_SCHEMA_TEXT_CHARS
        ):
            return f"must match the pattern {expected!r}"
        return "must match the schema's pattern"
    if keyword == "format":
        if isinstance(expected, str) and _FORMAT_NAME.fullmatch(expected):
            return f"must be a valid {expected}"
        return "must have the format the schema names"
    if keyword == "required":
        instance = error.instance if isinstance(error.instance, dict) else {}
        missing = [n for n in (expected or []) if isinstance(n, str) and n not in instance]
        if missing:
            return f"needs {_schema_names_text(missing, show_schema_values)}"
        return "is missing a required field"
    if keyword == "dependentRequired":
        instance = error.instance if isinstance(error.instance, dict) else {}
        for present, needed in (expected or {}).items():
            if present not in instance or not isinstance(needed, list):
                continue
            missing = [n for n in needed if isinstance(n, str) and n not in instance]
            if missing:
                if show_schema_values or _is_schema_name(present):
                    subject = f"field {_name_text(present)}"
                else:
                    subject = "a field"
                return f"{subject} needs {_schema_names_text(missing, show_schema_values)}"
        return "is missing a field another field depends on"
    if keyword == "additionalProperties":
        extras = _disallowed_keys(error, published=not show_schema_values)
        if extras:
            noun = _plural(len(extras), "field", "fields")
            return f"does not allow the {noun} {_names_text(extras)}"
        return "has a field the schema does not allow"
    if keyword == "unevaluatedProperties":
        return "has a field the schema does not allow"
    if keyword in ("items", "unevaluatedItems"):
        return "has more items than the schema allows"
    if keyword == "contains":
        return "must have an item that matches the schema's contains rule"
    if keyword == "uniqueItems":
        return "must not repeat an item"
    if keyword == "oneOf":
        return "must match exactly one of the shapes the schema allows"
    if keyword == "anyOf":
        return "must match at least one of the shapes the schema allows"
    if keyword == "allOf":
        return "must match every shape the schema requires"
    if keyword == "not":
        return "must not match the shape the schema excludes"
    if keyword is None:
        # A `false` subschema (`"properties": {"x": false}`, `"items": false`).
        # jsonschema records no path step for it, so the location is its parent.
        return "holds a value the schema does not allow here"
    return "does not satisfy the schema"


def schema_error_text(error: jsonschema.ValidationError, *, show_schema_values: bool) -> str:
    """Where a config failed and which rule it broke, never what it held.

    `at <path>: <rule>`, for example `at commands[0]: must be at most 512
    characters long`. An error from inside `propertyNames` is about a key's
    name, so its rule is prefixed `a field name`. See the block comment above for
    what may appear. `show_schema_values` is true only for HERD's own registry
    schemas; false means a driver-published schema, whose patterns this matches
    with RE2, as its judgment did.
    """
    rule = _rule_text(error, show_schema_values=show_schema_values)
    if "propertyNames" in error.absolute_schema_path:
        rule = f"a field name {rule}"
    return f"at {_path_text(error.absolute_path)}: {rule}"


# The refusal text before issue #1457: `<prefix>: config failed schema
# validation: <jsonschema message>`, whose message quotes the config. The prefix
# is `device` or `device ` and a Python `repr` string (single or double quoted,
# with backslash escapes), so this anchored pattern reads the prefix exactly and
# then needs `: ` right after `validation`; today's text always has ` at `
# there, so it never matches one.
_LEGACY_REFUSAL = re.compile(
    r"""(device(?: (?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"))?)"""
    r": config failed schema validation: ",
    re.DOTALL,
)
LEGACY_REFUSAL_WITHHELD = (
    "config failed schema validation "
    "(details withheld; recorded before values were removed from these messages)"
)


def withhold_legacy_refusal_text(text: str | None) -> str | None:
    """A stored refusal as a reader may see it.

    A run refused before issue #1457 stored jsonschema's message, which can
    quote the refused config, credentials included. Such text keeps its prefix
    and gets LEGACY_REFUSAL_WITHHELD in place of the rest; any other text,
    today's refusals included, is returned unchanged. Execution applies it to
    every run it answers (`ExecutionRunResponse`), so the stored row is left as
    it is and the API and the assistant never see the old message.
    """
    if not text:
        return text
    match = _LEGACY_REFUSAL.match(text)
    if match is None:
        return text
    return f"{match.group(1)}: {LEGACY_REFUSAL_WITHHELD}"


def _refusal(
    prefix: str,
    config: dict[str, Any],
    schema: dict[str, Any],
    *,
    published: bool,
) -> ConfigValidationError | None:
    """The refusal for `config`, or None when it satisfies `schema`.

    The error is BUILT, not raised from inside an `except` block, so the
    jsonschema error (whose message quotes the config) is neither the cause nor
    the context of the ConfigValidationError, and no traceback a logger prints
    can carry it. A registry refusal may quote the schema's own free text
    (HERD wrote it); a published schema's refusal may not (a driver wrote it).

    Both kinds of schema are judged by the one budgeted judgment
    (`_published_judgment`). A config a published schema cannot judge raises
    PublishedSchemaError, and the caller goes on to the registry; behind the registry
    there is no other schema, so a config it cannot judge within the judgment's bounds
    is refused, with CONFIG_NOT_JUDGED_TEXT whichever bound it was.
    """
    if published:
        error = _published_best_match(config, schema)
    else:
        try:
            error = _registry_best_match(config, schema)
        except _StepBudgetSpent:
            return ConfigValidationError(prefix, CONFIG_NOT_JUDGED_TEXT)
    if error is None:
        return None
    text = schema_error_text(error, show_schema_values=not published)
    return ConfigValidationError(prefix, f"config failed schema validation {text}")


def _registry_best_match(
    config: dict[str, Any], schema: dict[str, Any]
) -> jsonschema.ValidationError | None:
    """The library's best match for `config` against a registry schema, by the judgment
    and within the bounds of a published schema's (`_published_best_match`); raises
    _StepBudgetSpent, or the subclass of the bound that ended it, when the config needs
    more. The schema is HERD's own and within the structural bounds, so it is not read
    first. The errors the judgment made are released as there."""
    parents: list[Any] = []
    try:
        error, _ = _published_judgment(
            config,
            schema,
            budget=PUBLISHED_SCHEMA_STEP_BUDGET,
            parents=parents,
            compile_pattern=_registry_pattern,
        )
        return None if error is None else _detached(error)
    finally:
        _release_errors(parents)


def _published_best_match(
    config: dict[str, Any], schema: dict[str, Any]
) -> jsonschema.ValidationError | None:
    """The library's best match for `config` against a cleaned published schema,
    or PublishedSchemaError when the library cannot judge with that schema.

    A published schema is a program a driver wrote, and the library runs it: a
    cyclic `$ref` (or a long enough `$ref` chain) recurses past the interpreter's
    limit, a `$ref` it cannot follow raises its own reference error, and a `$ref`
    that lands on a list, a string, a number, or null, or a `multipleOf` it cannot
    divide by, raises a builtin error. Each means this schema gives no verdict,
    so each raises PublishedSchemaError naming only the class, and the caller
    falls back to the registry.

    The one exception kept: a RecursionError while `config` nests deeper than
    JSON_OBJECT_MAX_DEPTH is raised as it is, whatever caused it (a cyclic schema
    included), never a fallback. Every route holds a config to that bound, so a
    config past it is one only a retry of arguments stored before the bound can
    bring here, and its own depth can take the library past the limit against a
    healthy schema. Within the bound, a RecursionError is read as the schema's,
    whatever took the library past the limit, and this config falls back to the
    registry (a `properties` self-reference judges a config of the bound's depth;
    a schema with a long `$ref` chain at every level of the config can pass the
    limit on a config within the bound, and that config then falls back). Only
    the library's call is guarded: an error in HERD's own refusal text is not
    hidden behind a fallback.

    The judgment is held to PUBLISHED_SCHEMA_STEP_BUDGET steps, to
    PUBLISHED_SCHEMA_MAX_ERRORS errors made, to PUBLISHED_SCHEMA_CPU_SECONDS of the
    thread's processor time, and each pattern match to PATTERN_MATCH_STEP_CAP steps
    (`_published_judgment`); a config that needs more makes the schema unusable for
    that config, with the fixed text BUDGET_SPENT_TEXT, ERRORS_PAST_THE_CAP_TEXT,
    CPU_CEILING_TEXT, or MATCH_PAST_THE_CAP_TEXT.

    The error returned stands alone (`_detached`), and every link between the errors
    the judgment made is undone before this returns or raises (`_release_errors`), so
    no error of the judgment outlives the call but the one returned.
    """
    text: str
    parents: list[Any] = []
    try:
        error, _ = _published_judgment(
            config, schema, budget=PUBLISHED_SCHEMA_STEP_BUDGET, parents=parents
        )
        return None if error is None else _detached(error)
    except _CpuCeilingPassed:
        text = CPU_CEILING_TEXT
    except _MatchPastTheCap:
        text = MATCH_PAST_THE_CAP_TEXT
    except _ErrorsPastTheCap:
        text = ERRORS_PAST_THE_CAP_TEXT
    except _StepBudgetSpent:
        text = BUDGET_SPENT_TEXT
    except RecursionError:
        if nested_deeper_than(config, JSON_OBJECT_MAX_DEPTH):
            raise
        text = "published schema could not judge the config (RecursionError)"
    except Exception as exc:
        text = f"published schema could not judge the config ({type(exc).__name__})"
    finally:
        _release_errors(parents)
    # Raised here, after the `except` blocks, so the error has no context that
    # could carry the library's message, which quotes the schema.
    raise PublishedSchemaError(text)


BUDGET_SPENT_TEXT = (
    f"published schema could not judge the config within {PUBLISHED_SCHEMA_STEP_BUDGET} steps"
)
ERRORS_PAST_THE_CAP_TEXT = (
    f"published schema could not judge the config within {PUBLISHED_SCHEMA_MAX_ERRORS} errors"
)
CPU_CEILING_TEXT = (
    "published schema could not judge the config within "
    f"{round(PUBLISHED_SCHEMA_CPU_SECONDS * 1000)} milliseconds of processor time"
)
MATCH_PAST_THE_CAP_TEXT = (
    "published schema could not judge the config within "
    f"{PATTERN_MATCH_STEP_CAP} steps for one pattern match"
)
# The one refusal of a config the registry's schema cannot judge within the bounds of a
# judgment, whichever of them ended it.
CONFIG_NOT_JUDGED_TEXT = (
    "config holds more than one schema check covers; send one with fewer or shorter values"
)


def registry_schema_for(connection_type: str | None, *, role: str | None = None) -> dict[str, Any]:
    """The registry's schema for `connection_type`, or the ConfigValidationError of a
    non-empty config on a connection type that has none. It judges nothing, so a caller
    can ask it before a check that costs more."""
    prefix = _refusal_prefix(role)
    if connection_type is None:
        raise ConfigValidationError(
            prefix,
            "config was provided but connection_type is missing; "
            "cannot validate against any driver schema",
        )
    schema = CONFIG_SCHEMAS.get(connection_type)
    if schema is None:
        raise ConfigValidationError(
            prefix,
            f"connection_type {connection_type!r} does not accept "
            "a configure action; remove `config` from this device",
        )
    return schema


def _refusal_prefix(role: str | None) -> str:
    return f"device {role!r}" if role else "device"


def _judge(
    config: dict[str, Any], schema: dict[str, Any], *, role: str | None, published: bool
) -> None:
    """Raise the refusal of `config` against `schema`, if there is one."""
    refusal = _refusal(_refusal_prefix(role), config, schema, published=published)
    if refusal is not None:
        # Unbound as it leaves: the error's traceback holds this frame, so a frame
        # still holding the error would make a reference cycle that keeps the
        # frame's locals (the config, the schema) until the cycle collector runs.
        try:
            raise refusal
        finally:
            del refusal


def validate_device_config(
    connection_type: str | None,
    config: dict[str, Any] | None,
    *,
    role: str | None = None,
) -> None:
    """Validate a single device's config against the registry.

    No config (None or empty) is always allowed; it means no-op. Configs on
    a connection_type without a schema are rejected (`registry_schema_for`). Known
    connection types are judged by the one budgeted judgment, a published schema's
    (`_registry_best_match`).

    Raises ConfigValidationError with a role-prefixed message on failure so
    the caller can surface a useful 422 detail to the client. A schema refusal
    reads `<prefix>: config failed schema validation at <path>: <rule>`
    (`schema_error_text`): it names where the config is wrong and which rule it
    broke, with the registry's own allowed values, and never a value taken from
    the config. A config the judgment cannot finish within its bounds (the step
    budget, the cap on errors, the cap on one pattern match, the processor-time
    ceiling) is refused as `<prefix>: ` and CONFIG_NOT_JUDGED_TEXT.

    Synchronous: a coroutine calls it through `judge_on_a_worker`.
    """
    if not config:
        return
    _judge(config, registry_schema_for(connection_type, role=role), role=role, published=False)


def validate_device_config_with_schema(
    connection_type: str | None,
    config: dict[str, Any] | None,
    *,
    schema: dict[str, Any] | None = None,
    role: str | None = None,
) -> None:
    """Validate a device config, preferring a driver-published schema.

    When `schema` is None this is byte-for-byte `validate_device_config`
    (the registry path), so every existing driver that omits config_schema()
    behaves identically to today.

    When `schema` is provided it is the driver-published schema. It is
    sanitized (SSRF guard: non-local $ref rejected, $id/$anchor stripped) and
    pinned to draft 2020-12 before use. The same no-op fast path and the same
    role-prefixed error wording as the registry path apply, except that a
    refusal does not quote the driver's own free text (an `enum` or `const`
    value, a `pattern`); numbers, type names, and key names are shown on both
    paths. If the published schema is unsafe, invalid, or cannot be read
    (`_sanitize_published_schema`), or the schema library cannot judge the config
    with it (`_published_best_match`), this raises PublishedSchemaError so the
    CALLER can decide to fall back to the registry; sanitizing here, not at the
    HTTP boundary, keeps the SSRF guard right next to where the schema is used.
    It either judges the config or raises PublishedSchemaError, with one
    exception: a RecursionError while judging a config nested deeper than
    JSON_OBJECT_MAX_DEPTH is re-raised unchanged, whatever caused it. Reading the
    schema stops at PUBLISHED_SCHEMA_READ_CPU_SECONDS of processor time
    (READ_CEILING_TEXT). Judging stops at PUBLISHED_SCHEMA_STEP_BUDGET steps of the
    library's work, past PUBLISHED_SCHEMA_MAX_ERRORS errors, at
    PUBLISHED_SCHEMA_CPU_SECONDS of processor time (read between pieces of work), and
    before a pattern match priced over PATTERN_MATCH_STEP_CAP steps; a config that
    needs more raises PublishedSchemaError (BUDGET_SPENT_TEXT, ERRORS_PAST_THE_CAP_TEXT,
    CPU_CEILING_TEXT, or MATCH_PAST_THE_CAP_TEXT), and the published schema's patterns
    are compiled and matched with RE2, never Python's `re`.
    """
    if schema is None:
        validate_device_config(connection_type, config, role=role)
        return

    # Same no-op fast path as the registry validator.
    if not config:
        return

    _judge(config, _sanitize_published_schema(schema), role=role, published=True)


# One lock per event loop: asyncio primitives bind to the loop that first waits on
# them, and the tests run many loops in one process. A service runs one loop, so there
# it is one lock for the service.
_WORKER_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


async def judge_on_a_worker(validate: Callable[..., None], *args: Any, **kwargs: Any) -> None:
    """`validate(*args, **kwargs)`, one of the two validators above, on a worker thread
    (`asyncio.to_thread`): THE way a coroutine validates a config.

    One judgment at a time per event loop, the others waiting in turn. A caller gives its
    database connection back before it calls this, so none is held while it waits. A
    caller that is cancelled leaves its judgment to end by its own bounds, and the next
    one begins.
    """
    loop = asyncio.get_running_loop()
    lock = _WORKER_LOCKS.get(loop)
    if lock is None:
        lock = _WORKER_LOCKS[loop] = asyncio.Lock()
    async with lock:
        await asyncio.to_thread(validate, *args, **kwargs)
