"""HERD AI mock: a scripted, deterministic AI provider for the test stacks (issue #1408).

The gates, the CI integration job, and the nightly start the stack with
docker-compose.ai-mock.yml, which points the ai-orchestrator at this server instead
of a real model. A test of the product's AI code paths then gets a fixed answer, at
once, every time; whether a real model chooses well is a separate, opt-in question
(`make test-integration-ai`). Standard library only, one file, no state kept between
requests: every answer is a function of the request alone.

The wire formats, both answered on the same port:

- Anthropic Messages: `POST /v1/messages`, buffered or `"stream": true` (server-sent
  events in the order the Anthropic SDK accumulates: message_start, then per block
  content_block_start, its deltas, content_block_stop, then message_delta and
  message_stop). Text streams as one delta per word, STREAM_DELTA_SECONDS apart, so
  a streamed answer always arrives in several pieces, over time.
- OpenAI chat completions: `POST /v1/chat/completions`, buffered only.
- `GET /health` answers 200 `{"status": "ok", "model": "herd-ai-mock"}`.

The scripts, chosen from the request:

- A forced tool call (Anthropic `tool_choice` of type `tool`, OpenAI `tool_choice`
  naming a function) is answered by the builder of that tool: `propose_topology`
  (one device of the first template, in sorted order, the system prompt lists with at
  least one available device; `notes` names the attached files and every
  `HERDMARK-...` token the user message carries), `classify_purpose` (0.8 on the
  first category, in sorted order, whose name appears as a whole word in the
  `<purpose_text>` element, or in the whole message when it has none, else on
  `other`, else on the first category; 0.2 on the first other category), and
  `suggest_identity` (vendor `HERD AI Mock`, the template name as the model,
  confidence `low`), `draft_devices` (issue #2592; "Drafting devices", below),
  `map_columns` (issue #2608; "Mapping columns", below), `propose_template` (issue
  #2622; "Proposing a template", below), and `draft_recipe` (issue #2634: always the
  package DRAFTED_DRIVER, which passes the product's validation, under the name
  `herd-ai-mock-recipe`). Any
  other forced tool is unscripted. A question that holds `herd-ai-mock:cut` gets the
  call as an endpoint leaves it that met its token limit (issue #2634): under the stop
  reason `max_tokens` the first half of the input's keys (Anthropic), under `length` the
  first half of the arguments' text (OpenAI). One that holds
  `herd-ai-mock:null-counts` gets the whole call, with a null in place of each token
  count of its usage (issue #2662). An Anthropic forced choice
  (`tool_choice` of type `tool` or `any`) whose current question holds
  `herd-ai-mock:refuse-forced` is refused with HTTP 400 and FORCED_CHOICE_REFUSED_DETAIL,
  the error Anthropic documents for a model that does not support forced tool use
  (issue #1950); OpenAI requests are never refused this way.
- A request that offers exactly one tool, whose name has one of those builders,
  without naming it in a forced choice (for example Anthropic `tool_choice` of type
  `auto`, or none sent; OpenAI `"auto"`, or none sent) is answered by that builder too: the
  shape the product's structured calls send after a forced choice is refused (issue
  #1950). A tool choice of none still gets PLAIN_ANSWER, below.
- Any other request that offers tools without forcing one is the reservation assistant. The
  last line of the current question that holds `herd-ai-mock:<script> <arguments>`
  picks the script; with none, the answer is DEFAULT_ANSWER and no tool is called.
  `read <device uuid>` calls get_device, then answers with the name the result
  carries. `write <device uuid> <hostname>` calls get_device_config_schema, then,
  when `hostname` is an allowed key, propose_config_change, then, when that
  validated, schedule_config_apply, then answers. `docs <query>` calls search_docs,
  then read_doc of the first hit, then answers with its title. `deep <levels> <device
  uuid>` (issue #1914) calls get_device with an input nested `levels` deep (2 to
  DEEP_MAX_LEVELS, the input itself level 1, the chain of objects under `nest`), then
  answers with the `message` of the error result it got back, or says the call ran.
  `end-with-call <device uuid>` (issue #1929) answers END_WITH_CALL_ANSWER together
  with a get_device call, under the stop reason that ends a turn (`end_turn`, OpenAI
  `stop`), not the one that asks for a tool round. In the Anthropic form, the one the
  stacks run, that reply ends the product's tool loop while still holding a call; in the
  OpenAI form the product runs the call (AI-PROV-14, issue #1983). When the current turn
  already holds a call, it answers that the call was dispatched. `path <source uuid> <target
  uuid>` (issue #2149) calls find_path, then answers with every path the result
  carries, `the devices are connected; path 1: <hop> to <hop> ...; path 2: ...`, each
  hop written as the result gives it: its `device_name`, else its
  `device_description`, else `id <device_id>`, else `nothing`, so the answer shows
  what the product handed the model for every hop, an id included. `runs <limit>`
  (issue #2178) calls list_executions_for_reservation with that limit, then answers
  with every run the result carries, `the reservation has <n> runs; run 1: <action> on
  <device> with <driver> by <user>; run 2: ...`, and `, retried by <person>` after a
  run somebody retried, each written as the result gives it: its name, else its
  description, else `id <id>`, else `nothing`. `seed <key>` (issue #2178) calls no tool
  and answers with the value of the line `<key>: <value>` of the current question's
  `<reservation>` block, the first turn's seed, or says it has none. `slow <seconds>`
  (issue #2557) calls no tool and answers after that wait, at most MAX_SLOW_SECONDS. A
  script answers in
  text, never calls a tool, as soon as a step it needs failed or a tool it needs is
  not offered, and after MAX_TOOL_CALLS_PER_TURN calls in the current turn. An
  unknown script name is unscripted.
- A request that offers no tools, or offers them with a tool choice of none
  (Anthropic `tool_choice` of type `none`, OpenAI `tool_choice` `"none"`, which the
  assistant's closing call after its iteration cap sends), is answered with
  PLAIN_ANSWER.

Drafting devices. The builder reads the part of the message after the header of the
administrator's text, or of their remark. Each line whose first word (up to a space, a
comma, or a semicolon) holds a digit is a device of that name. Its values are the
`key=value` words after the name whose key is a field the tool offers, read as the field's
type, and a bare IPv4 address, which fills the first offered field, in the tool's order,
whose key holds `ip`, `host`, or `address`. For a remark the rows start as the current
rows: a line that names one of them changes its values, and another name adds a row. No
other line makes or changes a row. Directives, each on a line of its own:
`herd-ai-mock:without-values <name>` leaves the row without a value,
`herd-ai-mock:hold-password <name>` adds a value under `password`, which the product must
refuse, `herd-ai-mock:invent-value <name>` puts INVENTED_VALUE in its first offered text
field, `herd-ai-mock:drop <name>` leaves the row out, and `herd-ai-mock:slow <seconds>`
waits before the answer, at most MAX_SLOW_SECONDS. The explanation counts the rows.

Mapping columns. The builder reads the columns the message lists, one JSON object a line, and
of each only its number and its header: a table without headers gets no mapping. A
header equal to an offered field's key or label, in any case, maps its column to that field,
the first such column only; the first header `name`, `hostname`, or `device` is the name
column, null when there is none. A table has no line for a directive, so a directive is the
header of a column of its own: `herd-ai-mock:map-twice` maps that column to a field another
one has, `herd-ai-mock:map-unknown` maps a column that was not offered,
`herd-ai-mock:map-forbidden` maps that column to `password`, `herd-ai-mock:no-name` answers no
name column, `herd-ai-mock:add-values` adds a key that holds INVENTED_VALUE, and
`herd-ai-mock:slow <seconds>` waits as for a draft. The explanation counts the mapped columns.

Proposing a template. The builder reads the administrator's text, line by line. `name: <text>`,
`vendor:`, `model:`, `part number:`, and `description:`, in any case, give that part, null
without one. `field: <label>` is one field: its key is the label in lower case with `_` for
every other run of characters, and its kind is `password` when the label holds the word
"password", else `string`. `field: <label> = <choice> | <choice>` is a `dropdown` with those
choices, and `field: <label> (<kind>)` names the kind. `section: <name>` begins a section;
fields before the first one are in `General`. No other line makes anything. Directives, each
on a line of its own: `herd-ai-mock:password-as-text` proposes every password field as
`string`, `herd-ai-mock:add-secret` gives the first field `secret: false`,
`herd-ai-mock:add-default` gives it `default: INVENTED_VALUE`, `herd-ai-mock:add-driver` adds
a `driver` to the template, `herd-ai-mock:many-fields` proposes MANY_FIELDS fields,
`herd-ai-mock:second-call` answers with a second call of the tool, and
`herd-ai-mock:slow <seconds>` waits as for a draft. The explanation counts the fields.

Before any script, the history must pair every tool call with its result as the
real API of its wire format requires (issue #1929): Anthropic, every tool_use block
answered by a tool_result of its id in the very next message, a user message, and
every tool_result answering a tool_use of the message right before it, an assistant
message; OpenAI, every `tool_calls` id of an assistant message answered by a `tool`
message among the ones right after it, and every `tool` message answering a call of
the assistant message those tool messages follow. A history that breaks it is HTTP
400 with UNPAIRED_DETAIL in the provider's error shape, the status and error type
both real APIs answer an invalid request with, so a stored conversation that would
not replay to a real provider does not replay here either. The forced-choice refusal
comes next, before any builder.

Unscripted means HTTP 400 with UNSCRIPTED_DETAIL in the provider's error shape: a
fixed, recognizable refusal, never a guess and never a hang. A body that is not a
JSON object, or one whose fields have the wrong types, is 400 with one fixed detail;
a body over MAX_BODY_BYTES is 413 (not read), an unknown path is 404, another method
is 405. A connection that sends nothing for Handler.timeout seconds (a half-sent
body included) is closed without an answer. Token usage is a deterministic
estimate: a quarter of the request body's length for input, of the answer's JSON
for output, at least 1, or null where a question asks for that.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

logger = logging.getLogger("ai_mock")

LISTEN_PORT = 8000
MODEL = "herd-ai-mock"
MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_TOOL_CALLS_PER_TURN = 6
# The deepest tool input the `deep` script sends: the provider SDKs' JSON parsers
# take it, well inside the interpreter's own limit.
DEEP_MAX_LEVELS = 5000
# The pause after each streamed text delta: a streamed answer of n words takes n
# tenths of a second, so a browser test can watch it grow (a whole answer arriving in
# one network read renders only as the final bubble). Buffered answers do not wait.
STREAM_DELTA_SECONDS = 0.1

MAX_SLOW_SECONDS = 30.0
INVENTED_VALUE = "203.0.113.99"
DEFAULT_ANSWER = "herd-ai-mock answer: this reply is scripted and makes no tool call."
PLAIN_ANSWER = "herd-ai-mock answer: no tools were offered, so this is the fixed text reply."
END_WITH_CALL_ANSWER = "herd-ai-mock answer: this reply ends the turn and still holds a call."
UNSCRIPTED_DETAIL = "herd-ai-mock has no script for this request"
# Anthropic's documented 400 message for a forced tool choice on a model that does not
# support one (https://platform.claude.com/docs/en/api/errors, "Forced tool use not
# supported").
FORCED_CHOICE_REFUSED_DETAIL = (
    'tool_choice: type "tool" and "any" are not supported for this model.'
)
REFUSE_FORCED_DIRECTIVE = "herd-ai-mock:refuse-forced"
UNPAIRED_DETAIL = (
    "herd-ai-mock refuses this history: a tool call is not answered by its result in "
    "the next message, or a tool result answers no call of the message before it"
)
DIRECTIVE = re.compile(r"herd-ai-mock:([a-z-]+)[ \t]*([^\n]*)")
UUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
MARKER = re.compile(r"HERDMARK-[A-Za-z0-9-]+")
FILE_HEADER = re.compile(r"^=== FILE: (.+?)(?: \(truncated\))? ===$", re.MULTILINE)
PURPOSE_TEXT = re.compile(r"<purpose_text>(.*?)</purpose_text>", re.DOTALL)
SEED_BLOCK = re.compile(r"<reservation>\n(.*?)\n</reservation>", re.DOTALL)
TEMPLATE_NAME = re.compile(r"<template_name>(.*?)</template_name>", re.DOTALL)
DRAFT_TEXT = re.compile(
    r"^=== THE ADMINISTRATOR'S (?:TEXT|REMARK) \(data\) ===\n(.*)", re.DOTALL | re.MULTILINE
)
CURRENT_ROWS = re.compile(r"^=== CURRENT ROWS \(data\) ===\n([^\n]*)", re.MULTILINE)
TEMPLATE_FIELDS = re.compile(r"^=== TEMPLATE FIELDS ===\n([^\n]*)", re.MULTILINE)
TABLE_COLUMNS = re.compile(
    r"^=== COLUMNS OF THE TABLE \(data\) ===\n(.*)", re.DOTALL | re.MULTILINE
)
NAME_HEADERS = frozenset({"name", "hostname", "device"})
# The number `map-unknown` maps: past any table the product reads.
UNKNOWN_COLUMN = 999
# The fields `many-fields` proposes: one more than the product takes.
MANY_FIELDS = 61
TEMPLATE_LINE = re.compile(
    r"(name|vendor|model|part number|description|section|field):[ \t]*(.*\S)", re.IGNORECASE
)
FIELD_KIND = re.compile(r"(.*?)[ \t]*\((string|number|boolean|dropdown|password)\)")
IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
AVAILABLE_LINE = re.compile(r": (\d+) available$")


class Unscripted(Exception):
    """The request matches no script; answered with UNSCRIPTED_DETAIL."""


class BadRequest(Exception):
    """The request is not a well-formed provider request; the message is fixed text."""


class UnpairedHistory(Exception):
    """The history breaks its wire format's tool pairing rule; answered with
    UNPAIRED_DETAIL."""


class ForcedChoiceRefused(Exception):
    """An Anthropic forced tool choice the question asks to refuse; answered with
    FORCED_CHOICE_REFUSED_DETAIL."""


@dataclass
class ToolCall:
    name: str
    input: dict[str, Any]


@dataclass
class ToolResult:
    content: str
    is_error: bool


@dataclass
class Exchange:
    """One assistant tool call of the current turn and the result it got back."""

    name: str
    result: ToolResult | None


@dataclass
class Conversation:
    """A provider request, as the scripts read it."""

    system: str
    tools: dict[str, dict[str, Any]]
    forced_tool: str | None
    question: str
    exchanges: list[Exchange] = field(default_factory=list)
    assistant_turns: int = 0
    # The request's tool choice is none: its tools may not be called.
    tool_use_refused: bool = False
    # The history breaks the wire format's tool pairing rule.
    unpaired: bool = False
    # An Anthropic request whose tool choice forces a call (type `tool` or `any`) and
    # whose current question asks the mock to refuse that (REFUSE_FORCED_DIRECTIVE).
    refuse_forced_choice: bool = False


@dataclass
class Reply:
    text: str | None = None
    calls: list[ToolCall] = field(default_factory=list)
    # Sent under the stop reason that ends a turn even when it holds calls.
    ends_turn: bool = False
    # Sent as it stands at the token limit: a part of its calls, under that stop reason.
    cut: bool = False
    # Each token count of its usage is null, as some endpoints answer.
    null_counts: bool = False
    # Waited before the answer is sent.
    delay_seconds: float = 0.0


# --- The scripts ----------------------------------------------------------------


def reply_for(conversation: Conversation) -> tuple[str, Reply]:
    """(script name, reply) for a request; raises UnpairedHistory for a history that
    breaks the tool pairing rule, ForcedChoiceRefused for a forced choice the question
    asks to refuse, and Unscripted when no script applies."""
    if conversation.unpaired:
        raise UnpairedHistory
    if conversation.refuse_forced_choice:
        raise ForcedChoiceRefused
    if conversation.forced_tool is not None:
        builder = FORCED_TOOL_BUILDERS.get(conversation.forced_tool)
        if builder is None or conversation.forced_tool not in conversation.tools:
            raise Unscripted
        return conversation.forced_tool, _built(conversation, conversation.forced_tool)
    if not conversation.tools or conversation.tool_use_refused:
        return "plain", Reply(text=PLAIN_ANSWER)
    if len(conversation.tools) == 1:
        [name] = conversation.tools
        if name in FORCED_TOOL_BUILDERS:
            return name, _built(conversation, name)
    return assistant_reply(conversation)


def _built(conversation: Conversation, tool: str) -> Reply:
    """The one call of a tool that has a builder."""
    tool_input = FORCED_TOOL_BUILDERS[tool](conversation)
    calls = [ToolCall(tool, tool_input)]
    delay = 0.0
    if tool in ("draft_devices", "propose_template"):
        delay = _slow_seconds(conversation.question)
    elif tool == "map_columns":
        delay = _slow_seconds("\n".join(c["header"] for c in _table_columns(conversation)))
    scripts = _scripts(conversation.question)
    if tool == "propose_template" and "second-call" in scripts:
        calls.append(ToolCall(tool, tool_input))
    return Reply(
        calls=calls,
        delay_seconds=delay,
        cut="cut" in scripts,
        null_counts="null-counts" in scripts,
    )


def _scripts(question: str) -> set[str]:
    return {script for script, _arguments in DIRECTIVE.findall(question)}


def _slow_seconds(question: str) -> float:
    asked = [arguments for script, arguments in DIRECTIVE.findall(question) if script == "slow"]
    try:
        return min(max(float(asked[-1]), 0.0), MAX_SLOW_SECONDS) if asked else 0.0
    except ValueError:
        return 0.0


def _schema_enum(schema: dict[str, Any], *path: str) -> list[str]:
    node: Any = schema
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    enum = node.get("enum") if isinstance(node, dict) else None
    return sorted(str(v) for v in enum) if isinstance(enum, list) else []


def available_templates(system: str, names: list[str]) -> list[str]:
    """The names, sorted, whose line in the generator's inventory block shows at least
    one available device (`- <name>: <n> available`, or with a vendor and model in
    parentheses before the colon)."""
    found = []
    lines = system.splitlines()
    for name in sorted(names):
        for line in lines:
            if not line.startswith(f"- {name}:") and not line.startswith(f"- {name} ("):
                continue
            count = AVAILABLE_LINE.search(line)
            if count and int(count.group(1)) > 0:
                found.append(name)
                break
    return found


def topology_notes(files: list[str], markers: list[str]) -> str:
    """The `notes` of a scripted proposal: the attached file names in prompt order and
    each distinct `HERDMARK-...` token in order of first appearance, `none` for an
    empty list. The stack tests build their expected notes with this function."""
    return (
        f"herd-ai-mock saw {len(files)} attached file(s): {', '.join(files) or 'none'}; "
        f"markers: {', '.join(markers) or 'none'}"
    )


def build_topology(conversation: Conversation) -> dict[str, Any]:
    schema = conversation.tools["propose_topology"]
    names = _schema_enum(schema, "properties", "devices", "items", "properties", "template_name")
    if not names:
        names = [
            line[2:].split(":", 1)[0].split(" (", 1)[0]
            for line in conversation.system.splitlines()
            if line.startswith("- ") and AVAILABLE_LINE.search(line)
        ]
    usable = available_templates(conversation.system, names)
    files = FILE_HEADER.findall(conversation.question)
    markers = list(dict.fromkeys(MARKER.findall(conversation.question)))
    notes = topology_notes(files, markers)
    devices = [{"role": "mock-device-1", "template_name": usable[0]}] if usable else []
    return {
        "purpose": "herd-ai-mock topology",
        "devices": devices,
        "edges": [],
        "notes": notes,
    }


def _names(text: str, word: str) -> bool:
    """Whether `text` holds `word` as a whole word (letters, digits, `_` around it end
    it), so `other` is not found in `another`."""
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(word)}(?![A-Za-z0-9_])", text) is not None


def build_classification(conversation: Conversation) -> dict[str, Any]:
    schema = conversation.tools["classify_purpose"]
    categories = _schema_enum(
        schema, "properties", "distribution", "items", "properties", "category"
    )
    if not categories:
        raise Unscripted
    found = PURPOSE_TEXT.search(conversation.question)
    purpose = found.group(1) if found else conversation.question
    named = [c for c in categories if _names(purpose, c)]
    if named:
        top, reason = named[0], f"the purpose text names {named[0]}"
    elif "other" in categories:
        top, reason = "other", "the purpose text names no category"
    else:
        top, reason = categories[0], "the purpose text names no category"
    distribution = [{"category": top, "probability": 0.8}]
    second = [c for c in categories if c != top]
    if second:
        distribution.append({"category": second[0], "probability": 0.2})
    return {"distribution": distribution, "rationale": f"herd-ai-mock: {reason}"}


def build_identity(conversation: Conversation) -> dict[str, Any]:
    found = TEMPLATE_NAME.search(conversation.question)
    name = found.group(1).strip() if found else ""
    return {
        "vendor": "HERD AI Mock",
        "model": name or "unknown",
        "part_number": None,
        "confidence": "low",
        "reasoning": "herd-ai-mock: a fixed identity for every template",
    }


def _typed(text: str, field_type: str) -> Any:
    """A written value as the field's JSON type; as text when it does not read as one."""
    if field_type == "boolean" and text.lower() in ("true", "false"):
        return text.lower() == "true"
    if field_type == "number":
        try:
            return int(text) if text.lstrip("-").isdigit() else float(text)
        except ValueError:
            return text
    return text


def _line_values(words: list[str], offered: dict[str, str]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    address = next((k for k in offered if any(p in k for p in ("ip", "host", "address"))), None)
    for word in words:
        key, equals, text = word.partition("=")
        if equals and key in offered and text:
            values[key] = _typed(text, offered[key])
        elif address and IPV4.fullmatch(word):
            values.setdefault(address, word)
    return values


def build_devices(conversation: Conversation) -> dict[str, Any]:
    question = conversation.question
    item = conversation.tools["draft_devices"]["properties"]["devices"]["items"]["properties"]
    offered = {key: schema["type"] for key, schema in item["values"]["properties"].items()}
    current = CURRENT_ROWS.search(question)
    rows = {row["name"]: dict(row["values"]) for row in json.loads(current[1])} if current else {}
    found = DRAFT_TEXT.search(question)
    if found is None:
        raise Unscripted
    drafted: list[dict[str, Any]] = [{"name": n, "values": v} for n, v in rows.items()]
    for line in found[1].splitlines():
        words = [word for word in re.split(r"[\s,;]+", line) if word]
        if not words or not any(char.isdigit() for char in words[0]) or DIRECTIVE.search(line):
            continue
        values = _line_values(words[1:], offered)
        if words[0] in rows:
            rows[words[0]].update(values)
        else:
            drafted.append({"name": words[0], "values": values})
    for script, arguments in DIRECTIVE.findall(question):
        drafted = _directed(drafted, script, arguments.strip(), offered)
    return {"devices": drafted, "explanation": f"herd-ai-mock: {len(drafted)} device(s) drafted"}


def _directed(
    drafted: list[dict[str, Any]], script: str, name: str, offered: dict[str, str]
) -> list[dict[str, Any]]:
    """The rows after one directive of the text."""
    if script == "drop":
        return [device for device in drafted if device["name"] != name]
    text_field = next((key for key, kind in offered.items() if kind == "string"), None)
    for device in drafted:
        if device["name"] != name:
            continue
        if script == "without-values":
            device["values"] = {}
        elif script == "hold-password":
            device["values"]["password"] = "herd-ai-mock-made-this-up"
        elif script == "invent-value" and text_field:
            device["values"][text_field] = INVENTED_VALUE
    return drafted


def _table_columns(conversation: Conversation) -> list[dict[str, Any]]:
    """The columns the message lists: number, header, and the shapes of the cells of each."""
    found = TABLE_COLUMNS.search(conversation.question)
    if found is None:
        raise Unscripted
    return [json.loads(line) for line in found[1].splitlines() if line.startswith("{")]


def build_mapping(conversation: Conversation) -> dict[str, Any]:
    columns = _table_columns(conversation)
    described = TEMPLATE_FIELDS.search(conversation.question)
    entry = conversation.tools["map_columns"]["properties"]["fields"]["items"]["properties"]
    offered = entry["field"].get("enum", [])
    key_of: dict[str, str] = {}
    for field_ in json.loads(described[1]) if described else []:
        if field_["key"] in offered:
            key_of |= {field_["label"].lower(): field_["key"], field_["key"].lower(): field_["key"]}
    pairs: dict[str, int] = {}
    name_column = None
    for column in columns:
        header = column["header"].lower()
        if header in key_of:
            pairs.setdefault(key_of[header], column["number"])
        if name_column is None and header in NAME_HEADERS:
            name_column = column["number"]
    fields = [{"column": column, "field": key} for key, column in pairs.items()]
    answer = {
        "name_column": name_column,
        "fields": fields,
        "explanation": f"herd-ai-mock: {len(fields)} column(s) mapped",
    }
    for column in columns:
        for script, _arguments in DIRECTIVE.findall(column["header"]):
            _misdirect(answer, script, column["number"])
    return answer


def _misdirect(answer: dict[str, Any], script: str, number: int) -> None:
    """The answer after one directive, each of which the product must refuse."""
    if script == "map-twice" and answer["fields"]:
        answer["fields"].append({"column": number, "field": answer["fields"][0]["field"]})
    elif script == "map-unknown":
        answer["fields"].append({"column": UNKNOWN_COLUMN, "field": "ip"})
    elif script == "map-forbidden":
        answer["fields"].append({"column": number, "field": "password"})
    elif script == "no-name":
        answer["name_column"] = None
    elif script == "add-values":
        answer["values"] = {"ip": INVENTED_VALUE}


def _proposed_field(written: str) -> dict[str, Any]:
    """The field of one `field:` line."""
    label, equals, choices = (part.strip() for part in written.partition("="))
    named = FIELD_KIND.fullmatch(label)
    if named:
        label, kind = named[1], named[2]
    elif equals:
        kind = "dropdown"
    else:
        kind = "password" if _names(label.lower(), "password") else "string"
    return {
        "key": re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_"),
        "label": label,
        "type": kind,
        "required": False,
        "options": [choice.strip() for choice in choices.split("|")] if equals else None,
    }


def build_template(conversation: Conversation) -> dict[str, Any]:
    found = DRAFT_TEXT.search(conversation.question)
    if found is None:
        raise Unscripted
    answer: dict[str, Any] = dict.fromkeys(
        ("name", "vendor", "model", "part_number", "description")
    )
    sections: list[dict[str, Any]] = []
    for line in found[1].splitlines():
        read = TEMPLATE_LINE.fullmatch(line.strip())
        if read is None:
            continue
        what, written = read[1].lower().replace(" ", "_"), read[2]
        if what == "section":
            sections.append({"name": written, "fields": []})
        elif what == "field":
            if not sections:
                sections.append({"name": "General", "fields": []})
            sections[-1]["fields"].append(_proposed_field(written))
        else:
            answer[what] = written
    answer["sections"] = sections
    for script in _scripts(found[1]):
        _mispropose(answer, script)
    count = sum(len(section["fields"]) for section in answer["sections"])
    answer["explanation"] = f"herd-ai-mock: {count} field(s) proposed"
    return answer


def _mispropose(answer: dict[str, Any], script: str) -> None:
    """The proposal after one directive. All but `password-as-text` the product refuses."""
    fields = [field_ for section in answer["sections"] for field_ in section["fields"]]
    if script == "password-as-text":
        for field_ in fields:
            field_["type"] = "string" if field_["type"] == "password" else field_["type"]
    elif script == "add-secret" and fields:
        fields[0]["secret"] = False
    elif script == "add-default" and fields:
        fields[0]["default"] = INVENTED_VALUE
    elif script == "add-driver":
        answer["driver"] = "herd-ai-mock-driver"
    elif script == "many-fields":
        many = [_proposed_field(f"Field {number}") for number in range(1, MANY_FIELDS + 1)]
        answer["sections"] = [{"name": "General", "fields": many}]


DRAFTED_DRIVER = """class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return {"success": True, "simulated": True}

    def logout(self):
        return {"success": True, "simulated": True}

    def create_instance(self, **_):
        name = "herd-" + str(self.context.get("HERD_request_id", ""))
        return {"success": True, "instance_ref": name, "field_data": {}, "simulated": True}

    def destroy_instance(self, instance_ref=None, **_):
        return {"success": True, "keyed": instance_ref is None, "simulated": True}

    def status(self):
        return {"reachable": True, "simulated": True}
"""


def build_recipe(conversation: Conversation) -> dict[str, Any]:
    return {
        "driver_py": DRAFTED_DRIVER,
        "driver_metadata": {"name": "herd-ai-mock-recipe", "version": "0.1.0"},
        "explanation": "herd-ai-mock: a fixed recipe that only simulates",
    }


FORCED_TOOL_BUILDERS = {
    "propose_topology": build_topology,
    "classify_purpose": build_classification,
    "suggest_identity": build_identity,
    "draft_devices": build_devices,
    "map_columns": build_mapping,
    "propose_template": build_template,
    "draft_recipe": build_recipe,
}


def _result_json(exchange: Exchange) -> dict[str, Any] | None:
    """The tool result as a JSON object, or None for an error or an unreadable one."""
    if exchange.result is None or exchange.result.is_error:
        return None
    try:
        value = json.loads(exchange.result.content)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _answer(text: str) -> Reply:
    return Reply(text=f"herd-ai-mock answer: {text}")


def _call(conversation: Conversation, name: str, tool_input: dict[str, Any]) -> Reply:
    if name not in conversation.tools:
        return _answer(f"the tool {name} is not offered")
    return Reply(calls=[ToolCall(name, tool_input)])


def _directive(question: str) -> tuple[str, str] | None:
    found = DIRECTIVE.findall(question)
    return (found[-1][0], found[-1][1].strip()) if found else None


def assistant_reply(conversation: Conversation) -> tuple[str, Reply]:
    directive = _directive(conversation.question)
    if directive is None:
        return "assistant", Reply(text=DEFAULT_ANSWER)
    script, arguments = directive
    steps = ASSISTANT_SCRIPTS.get(script)
    if steps is None:
        raise Unscripted
    if len(conversation.exchanges) >= MAX_TOOL_CALLS_PER_TURN:
        return script, _answer("the tool call budget of this turn is spent")
    return script, steps(conversation, arguments)


def read_script(conversation: Conversation, arguments: str) -> Reply:
    device = UUID.search(arguments)
    if device is None:
        return _answer("read needs a device id")
    if not conversation.exchanges:
        return _call(conversation, "get_device", {"device_id": device.group(0)})
    result = _result_json(conversation.exchanges[-1])
    if result is None:
        return _answer("get_device failed")
    return _answer(f"the device is named {result.get('name')}")


def write_script(conversation: Conversation, arguments: str) -> Reply:
    device = UUID.search(arguments)
    rest = arguments[device.end() :].split() if device else []
    if device is None or not rest:
        return _answer("write needs a device id and a hostname")
    device_id, hostname = device.group(0), rest[0]
    done = [e.name for e in conversation.exchanges]
    if not done:
        return _call(conversation, "get_device_config_schema", {"device_id": device_id})
    last = _result_json(conversation.exchanges[-1])
    if done == ["get_device_config_schema"]:
        if last is None or "hostname" not in (last.get("allowed_keys") or []):
            return _answer("the device schema does not allow a hostname")
        return _call(
            conversation,
            "propose_config_change",
            {
                "device_id": device_id,
                "config_payload": {"hostname": hostname},
                "description": "herd-ai-mock hostname change",
            },
        )
    if done == ["get_device_config_schema", "propose_config_change"]:
        if last is None or last.get("validation") != "ok" or not last.get("version_id"):
            return _answer("the config change did not validate")
        return _call(
            conversation,
            "schedule_config_apply",
            {"device_id": device_id, "version_id": str(last["version_id"])},
        )
    if last is None:
        return _answer("the dry run could not be scheduled")
    return _answer("the dry run is scheduled; confirm it in the assistant tab")


def docs_script(conversation: Conversation, arguments: str) -> Reply:
    if not arguments:
        return _answer("docs needs a query")
    done = [e.name for e in conversation.exchanges]
    if not done:
        return _call(conversation, "search_docs", {"query": arguments})
    last = _result_json(conversation.exchanges[-1])
    if done == ["search_docs"]:
        hits = (last or {}).get("hits") or []
        if not hits or not isinstance(hits[0], dict):
            return _answer("the documentation search found nothing")
        hit = hits[0]
        return _call(
            conversation, "read_doc", {"source": hit.get("source"), "path": hit.get("path")}
        )
    if last is None:
        return _answer("the documentation page could not be read")
    return _answer(f"according to the manual page {last.get('title')}")


def nested_input(levels: int, device_id: str) -> dict[str, Any]:
    """The get_device input of the `deep` script: nested exactly `levels` deep, the
    input itself level 1, with a chain of objects under `nest`."""
    chain: dict[str, Any] = {}
    for _ in range(levels - 2):
        chain = {"k": chain}
    return {"device_id": device_id, "nest": chain}


def deep_script(conversation: Conversation, arguments: str) -> Reply:
    found = re.match(r"([0-9]+)\s", arguments)
    device = UUID.search(arguments)
    if found is None or device is None or not 2 <= int(found.group(1)) <= DEEP_MAX_LEVELS:
        return _answer(f"deep needs a level count of 2 to {DEEP_MAX_LEVELS} and a device id")
    if not conversation.exchanges:
        return _call(conversation, "get_device", nested_input(int(found.group(1)), device.group(0)))
    result = conversation.exchanges[-1].result
    if result is None or not result.is_error:
        return _answer("get_device ran the nested call")
    try:
        message = json.loads(result.content).get("message")
    except (ValueError, AttributeError):
        message = None
    return _answer(f"get_device refused the call: {message}")


def end_with_call_script(conversation: Conversation, arguments: str) -> Reply:
    device = UUID.search(arguments)
    if device is None:
        return _answer("end-with-call needs a device id")
    if conversation.exchanges:
        return _answer("the get_device call of end-with-call was dispatched")
    if "get_device" not in conversation.tools:
        return _answer("the tool get_device is not offered")
    return Reply(
        text=END_WITH_CALL_ANSWER,
        calls=[ToolCall("get_device", {"device_id": device.group(0)})],
        ends_turn=True,
    )


def hop_words(hop: Any) -> str:
    """How the `path` script writes one hop: exactly what the result gives it to call
    the device by, an id when that is all it got."""
    if not isinstance(hop, dict):
        return "nothing"
    for key in ("device_name", "device_description"):
        if isinstance(hop.get(key), str) and hop[key]:
            return hop[key]
    if hop.get("device_id"):
        return f"id {hop['device_id']}"
    return "nothing"


def path_answer(paths: list[Any]) -> str:
    """The `path` script's answer after its prefix. The stack tests build the line
    they expect for a path with hop_words."""
    parts = ["the devices are connected"]
    for n, path in enumerate(paths, start=1):
        hops = path if isinstance(path, list) else []
        parts.append(f"path {n}: " + " to ".join(hop_words(hop) for hop in hops))
    return "; ".join(parts)


def path_script(conversation: Conversation, arguments: str) -> Reply:
    devices = UUID.findall(arguments)
    if len(devices) < 2:
        return _answer("path needs two device ids")
    if not conversation.exchanges:
        return _call(
            conversation,
            "find_path",
            {"source_device_id": devices[0], "target_device_id": devices[1]},
        )
    result = _result_json(conversation.exchanges[-1])
    if result is None:
        return _answer("find_path failed")
    paths = result.get("paths")
    if not result.get("reachable") or not isinstance(paths, list) or not paths:
        return _answer("the devices are not connected")
    return _answer(path_answer(paths))


def run_words(run: dict[str, Any], id_key: str, prefix: str) -> str:
    """How the `runs` script writes one thing of a run: exactly what the result gives it
    to call the thing by, an id when that is all it got."""
    for key in (f"{prefix}_name", f"{prefix}_description"):
        if isinstance(run.get(key), str) and run[key]:
            return run[key]
    return f"id {run[id_key]}" if run.get(id_key) else "nothing"


def runs_answer(runs: list[Any]) -> str:
    """The `runs` script's answer after its prefix."""
    parts = [f"the reservation has {len(runs)} runs"]
    for n, run in enumerate(runs, start=1):
        run = run if isinstance(run, dict) else {}
        line = (
            f"run {n}: {run.get('action')} on {run_words(run, 'device_id', 'device')} "
            f"with {run_words(run, 'driver_id', 'driver')} "
            f"by {run_words(run, 'user_id', 'user')}"
        )
        if run.get("retried_by"):
            line += f", retried by {run_words(run, 'retried_by', 'retried_by')}"
        parts.append(line)
    return "; ".join(parts)


def runs_script(conversation: Conversation, arguments: str) -> Reply:
    if not arguments.isascii() or not arguments.isdigit():
        return _answer("runs needs a limit")
    if not conversation.exchanges:
        return _call(conversation, "list_executions_for_reservation", {"limit": int(arguments)})
    result = _result_json(conversation.exchanges[-1])
    runs = result.get("items") if result is not None else None
    if not isinstance(runs, list):
        return _answer("list_executions_for_reservation failed")
    return _answer(runs_answer(runs))


def seed_script(conversation: Conversation, arguments: str) -> Reply:
    block = SEED_BLOCK.search(conversation.question)
    for line in block.group(1).splitlines() if block else []:
        key, separator, value = line.strip().partition(": ")
        if separator and key == arguments:
            return _answer(f"the seed gives {key} as {value}")
    return _answer(f"the seed gives no {arguments}")


def slow_script(conversation: Conversation, arguments: str) -> Reply:
    reply = _answer("this answer took its time")
    reply.delay_seconds = _slow_seconds(conversation.question)
    return reply


ASSISTANT_SCRIPTS = {
    "read": read_script,
    "write": write_script,
    "docs": docs_script,
    "deep": deep_script,
    "end-with-call": end_with_call_script,
    "path": path_script,
    "runs": runs_script,
    "seed": seed_script,
    "slow": slow_script,
}


# --- Reading a request ------------------------------------------------------------


def _text_of(content: Any) -> str:
    """The text of an Anthropic or OpenAI content value: a string, or a list of parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def _current_turn(turns: list[tuple[str, Any]]) -> tuple[str, int]:
    """(question, index of the first message after it) for the last plain user text."""
    for index in range(len(turns) - 1, -1, -1):
        kind, value = turns[index]
        if kind == "question":
            return value, index + 1
    return "", 0


def _exchanges(turns: list[tuple[str, Any]]) -> list[Exchange]:
    """The current turn's tool calls, each with its result when one came back."""
    calls: list[tuple[str, Exchange]] = []
    for kind, value in turns:
        if kind == "calls":
            calls.extend((call_id, Exchange(name=name, result=None)) for call_id, name in value)
        elif kind == "result":
            call_id, result = value
            for known_id, exchange in calls:
                if known_id == call_id:
                    exchange.result = result
    return [exchange for _, exchange in calls]


def _require_list(value: Any, what: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise BadRequest(f"{what} must be a list")
    return value


def _block_ids(message: Any, block_type: str, key: str) -> set[str]:
    """The `key` of every `block_type` block of an Anthropic message's content."""
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return set()
    return {
        str(part.get(key))
        for part in content
        if isinstance(part, dict) and part.get("type") == block_type
    }


def anthropic_unpaired(messages: list[Any]) -> bool:
    """Whether an Anthropic history breaks the pairing rule: a tool_use block not
    answered by a tool_result of its id in the very next message, a user message, or
    a tool_result that answers no tool_use of the message right before it, an
    assistant message."""
    for index, message in enumerate(messages):
        calls = _block_ids(message, "tool_use", "id")
        if calls:
            following = messages[index + 1] if index + 1 < len(messages) else None
            answered = (
                _block_ids(following, "tool_result", "tool_use_id")
                if isinstance(following, dict) and following.get("role") == "user"
                else set()
            )
            if calls - answered:
                return True
        results = _block_ids(message, "tool_result", "tool_use_id")
        if results:
            before = messages[index - 1] if index > 0 else None
            asked = (
                _block_ids(before, "tool_use", "id")
                if isinstance(before, dict) and before.get("role") == "assistant"
                else set()
            )
            if results - asked:
                return True
    return False


def openai_unpaired(messages: list[Any]) -> bool:
    """Whether an OpenAI history breaks the pairing rule: a `tool_calls` id of an
    assistant message not answered by a `tool` message among the ones right after it,
    or a `tool` message that answers no open call of the assistant message those
    tool messages follow (a second answer to one call included)."""
    open_calls: set[str] = set()
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "tool":
            call_id = str(message.get("tool_call_id"))
            if call_id not in open_calls:
                return True
            open_calls.discard(call_id)
            continue
        if open_calls:
            return True
        calls = message.get("tool_calls") if message.get("role") == "assistant" else None
        open_calls = {
            str(c.get("id"))
            for c in (calls if isinstance(calls, list) else [])
            if isinstance(c, dict)
        }
    return bool(open_calls)


def read_anthropic(body: dict[str, Any]) -> Conversation:
    system = body.get("system")
    system_text = _text_of(system)
    tools = {
        str(t.get("name")): t.get("input_schema") or {}
        for t in _require_list(body.get("tools"), "tools")
        if isinstance(t, dict)
    }
    choice = body.get("tool_choice")
    forced = None
    if isinstance(choice, dict) and choice.get("type") == "tool":
        forced = str(choice.get("name"))
    refused = isinstance(choice, dict) and choice.get("type") == "none"
    turns: list[tuple[str, Any]] = []
    assistant_turns = 0
    for message in _require_list(body.get("messages"), "messages"):
        if not isinstance(message, dict):
            raise BadRequest("every message must be an object")
        content = message.get("content")
        parts = content if isinstance(content, list) else [{"type": "text", "text": content}]
        if message.get("role") == "assistant":
            assistant_turns += 1
            calls = [
                (str(p.get("id")), str(p.get("name")))
                for p in parts
                if isinstance(p, dict) and p.get("type") == "tool_use"
            ]
            if calls:
                turns.append(("calls", calls))
            continue
        results = [p for p in parts if isinstance(p, dict) and p.get("type") == "tool_result"]
        for part in results:
            turns.append(
                (
                    "result",
                    (
                        str(part.get("tool_use_id")),
                        ToolResult(_text_of(part.get("content")), bool(part.get("is_error"))),
                    ),
                )
            )
        if not results:
            turns.append(("question", _text_of(parts)))
    question, start = _current_turn(turns)
    forcing = isinstance(choice, dict) and choice.get("type") in ("tool", "any")
    return Conversation(
        system=system_text,
        tools=tools,
        forced_tool=forced,
        question=question,
        exchanges=_exchanges(turns[start:]),
        assistant_turns=assistant_turns,
        tool_use_refused=refused,
        unpaired=anthropic_unpaired(body.get("messages") or []),
        refuse_forced_choice=forcing and REFUSE_FORCED_DIRECTIVE in question,
    )


# The OpenAI provider marks a failed tool result with this prefix, having no flag.
OPENAI_TOOL_ERROR_PREFIX = "[tool error] "


def read_openai(body: dict[str, Any]) -> Conversation:
    tools: dict[str, dict[str, Any]] = {}
    for tool in _require_list(body.get("tools"), "tools"):
        function = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(function, dict):
            tools[str(function.get("name"))] = function.get("parameters") or {}
    choice = body.get("tool_choice")
    forced = None
    if isinstance(choice, dict) and isinstance(choice.get("function"), dict):
        forced = str(choice["function"].get("name"))
    system_parts: list[str] = []
    turns: list[tuple[str, Any]] = []
    assistant_turns = 0
    for message in _require_list(body.get("messages"), "messages"):
        if not isinstance(message, dict):
            raise BadRequest("every message must be an object")
        role = message.get("role")
        content = _text_of(message.get("content"))
        if role == "system":
            system_parts.append(content)
        elif role == "assistant":
            assistant_turns += 1
            calls = [
                (str(c.get("id")), str((c.get("function") or {}).get("name")))
                for c in _require_list(message.get("tool_calls"), "tool_calls")
                if isinstance(c, dict)
            ]
            if calls:
                turns.append(("calls", calls))
        elif role == "tool":
            is_error = content.startswith(OPENAI_TOOL_ERROR_PREFIX)
            if is_error:
                content = content[len(OPENAI_TOOL_ERROR_PREFIX) :]
            turns.append(
                ("result", (str(message.get("tool_call_id")), ToolResult(content, is_error)))
            )
        else:
            turns.append(("question", content))
    question, start = _current_turn(turns)
    return Conversation(
        system="\n".join(system_parts),
        tools=tools,
        forced_tool=forced,
        question=question,
        exchanges=_exchanges(turns[start:]),
        assistant_turns=assistant_turns,
        tool_use_refused=choice == "none",
        unpaired=openai_unpaired(body.get("messages") or []),
    )


# --- Writing a reply -------------------------------------------------------------


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _call_id(prefix: str, conversation: Conversation, index: int) -> str:
    return f"{prefix}_mock_{conversation.assistant_turns}_{index}"


def _usage(reply: Reply, **counts: int) -> dict[str, int | None]:
    return dict.fromkeys(counts) if reply.null_counts else counts


def _first_half(tool_input: dict[str, Any]) -> dict[str, Any]:
    return dict(list(tool_input.items())[: len(tool_input) // 2])


def anthropic_message(conversation: Conversation, reply: Reply, input_tokens: int) -> dict:
    content: list[dict[str, Any]] = []
    if reply.text:
        content.append({"type": "text", "text": reply.text})
    for index, call in enumerate(reply.calls):
        content.append(
            {
                "type": "tool_use",
                "id": _call_id("toolu", conversation, index),
                "name": call.name,
                "input": _first_half(call.input) if reply.cut else call.input,
            }
        )
    stop_reason = "tool_use" if reply.calls and not reply.ends_turn else "end_turn"
    return {
        "id": f"msg_mock_{conversation.assistant_turns}",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": content,
        "stop_reason": "max_tokens" if reply.cut else stop_reason,
        "stop_sequence": None,
        "usage": _usage(
            reply, input_tokens=input_tokens, output_tokens=_tokens(json.dumps(content))
        ),
    }


def _words(text: str) -> list[str]:
    """The text cut after each space, so the pieces join back to the text exactly."""
    pieces = re.findall(r"\S+\s*|\s+", text)
    return pieces or [text]


def anthropic_events(message: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The server-sent events of `message`, streamed."""
    start = dict(message, content=[], stop_reason=None)
    start["usage"] = {"input_tokens": message["usage"]["input_tokens"], "output_tokens": 1}
    events: list[tuple[str, dict[str, Any]]] = [
        ("message_start", {"type": "message_start", "message": start})
    ]
    for index, block in enumerate(message["content"]):
        if block["type"] == "text":
            opening = {"type": "text", "text": ""}
            deltas = [{"type": "text_delta", "text": piece} for piece in _words(block["text"])]
        else:
            opening = {**block, "input": {}}
            encoded = json.dumps(block["input"])
            half = len(encoded) // 2
            deltas = [
                {"type": "input_json_delta", "partial_json": part}
                for part in (encoded[:half], encoded[half:])
                if part
            ]
        events.append(
            (
                "content_block_start",
                {"type": "content_block_start", "index": index, "content_block": opening},
            )
        )
        events.extend(
            ("content_block_delta", {"type": "content_block_delta", "index": index, "delta": d})
            for d in deltas
        )
        events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
                "usage": {"output_tokens": message["usage"]["output_tokens"]},
            },
        )
    )
    events.append(("message_stop", {"type": "message_stop"}))
    return events


def openai_completion(conversation: Conversation, reply: Reply, input_tokens: int) -> dict:
    message: dict[str, Any] = {"role": "assistant", "content": reply.text}
    if reply.calls:
        message["tool_calls"] = [
            {
                "id": _call_id("call", conversation, index),
                "type": "function",
                "function": {"name": call.name, "arguments": json.dumps(call.input)},
            }
            for index, call in enumerate(reply.calls)
        ]
    if reply.cut:
        for call in message["tool_calls"]:
            written = call["function"]["arguments"]
            call["function"]["arguments"] = written[: len(written) // 2]
    finish_reason = "tool_calls" if reply.calls and not reply.ends_turn else "stop"
    output_tokens = _tokens(json.dumps(message))
    return {
        "id": f"chatcmpl-mock-{conversation.assistant_turns}",
        "object": "chat.completion",
        "created": 0,
        "model": MODEL,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "length" if reply.cut else finish_reason,
                "logprobs": None,
            }
        ],
        "usage": _usage(
            reply,
            prompt_tokens=input_tokens,
            completion_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
        ),
    }


def anthropic_error(message: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": "invalid_request_error", "message": message}}


def openai_error(message: str) -> dict[str, Any]:
    return {"error": {"message": message, "type": "invalid_request_error", "code": None}}


# --- The HTTP surface ------------------------------------------------------------

ANTHROPIC_PATH = "/v1/messages"
OPENAI_PATH = "/v1/chat/completions"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "herd-ai-mock"
    sys_version = ""
    # Seconds a socket read may wait (socketserver.StreamRequestHandler sets it on the
    # connection). Past it the read raises TimeoutError, which
    # BaseHTTPRequestHandler.handle_one_request turns into closing the connection, so
    # a client that stops halfway through a body cannot hold a thread for ever.
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Silenced: each request is logged once, by _log, with no request content."""

    def _log(self, status: int, script: str) -> None:
        logger.info("%s %s %d script=%s", self.command, self.path, status, script)

    def _send_json(self, status: int, payload: dict[str, Any], script: str) -> None:
        body = json.dumps(payload).encode()
        # Logged before the answer is written, so the line is there once a client
        # has the answer.
        self._log(status, script)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_events(self, events: list[tuple[str, dict[str, Any]]], script: str) -> None:
        self._log(200, script)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        for name, data in events:
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()
            if data.get("delta", {}).get("type") == "text_delta":
                time.sleep(STREAM_DELTA_SECONDS)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._send_json(200, {"status": "ok", "model": MODEL}, "health")
        elif self.path in (ANTHROPIC_PATH, OPENAI_PATH):
            self._send_json(405, openai_error("method not allowed"), "none")
        else:
            self._send_json(404, openai_error("not found"), "none")

    def do_POST(self) -> None:  # noqa: N802
        if self.path == ANTHROPIC_PATH:
            reader, error = read_anthropic, anthropic_error
        elif self.path == OPENAI_PATH:
            reader, error = read_openai, openai_error
        elif self.path == "/health":
            self._send_json(405, openai_error("method not allowed"), "none")
            return
        else:
            self._send_json(404, openai_error("not found"), "none")
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if length < 0:
            self.close_connection = True
            self._send_json(400, error("a Content-Length is required"), "none")
            return
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            self._send_json(413, error("the request body is too large"), "none")
            return
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise BadRequest("the body must be a JSON object")
            conversation = reader(body)
            script, reply = reply_for(conversation)
        # ValueError covers a body that is not JSON (or not UTF-8); AttributeError and
        # TypeError a field of the wrong type deeper in (a string where an object or a
        # list belongs), which the readers and the scripts do not check one by one.
        except (ValueError, BadRequest, AttributeError, TypeError):
            self._send_json(400, error("the body is not a valid request"), "none")
            return
        except Unscripted:
            self._send_json(400, error(UNSCRIPTED_DETAIL), "unscripted")
            return
        except UnpairedHistory:
            self._send_json(400, error(UNPAIRED_DETAIL), "unpaired")
            return
        except ForcedChoiceRefused:
            self._send_json(400, error(FORCED_CHOICE_REFUSED_DETAIL), "refuse-forced")
            return
        time.sleep(reply.delay_seconds)
        input_tokens = _tokens(raw.decode("utf-8", "replace"))
        if reader is read_openai:
            self._send_json(200, openai_completion(conversation, reply, input_tokens), script)
            return
        message = anthropic_message(conversation, reply, input_tokens)
        if body.get("stream") is True:
            self._send_events(anthropic_events(message), script)
        else:
            self._send_json(200, message, script)


class MockServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, Handler)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    server = MockServer(("0.0.0.0", LISTEN_PORT))
    logger.info("herd-ai-mock listening on port %d", LISTEN_PORT)
    server.serve_forever()


if __name__ == "__main__":
    main()
