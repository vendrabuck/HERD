"""The rule each schema setting's value must pass before the config service writes it
(OPS-CONFIG-36): a value every service that reads the setting starts with.

Once a save drops the bootstrap marker, config.json outranks the environment in every
service (OPS-SET-1), so a value one of them cannot load stops that service at its next
start. The config service cannot import the services' Settings (each is the package
`app`, and this service ships no herd_common), so this module copies what they do with
each value, judged with pydantic, the library their Settings validate with, in the
same version (one workspace lock):

- a `number` field is an integer, read as pydantic reads an `int` field: an integer, a
  JSON boolean, a float with no fraction, or text such as `" 12 "`, `"1_000"`, or
  `"3.0"`; never `1.5`, `"1e3"`, or a list. Its schema `min` and `max`, where set, are
  the readers' `ge` and `le`;
- a `dropdown` whose options are `true` and `false` is a boolean, read as pydantic
  reads a `bool` field (a JSON boolean, 0 or 1, and `1`, `0`, `true`, `false`, `yes`,
  `no`, `on`, `off`, `t`, `f`, `y`, `n` in any case, never trimmed);
- any other `dropdown` is exactly one of its options, as a `Literal` field reads it;
- every other field is text: a JSON string, never a number or a boolean;
- LOG_LEVEL, a text field to the services, is held to what their logging setup
  honours, by decision: `setup_logging` sets the level `LOG_LEVEL.upper()` names in the
  `logging` module and silently uses INFO for any other value (and stops at start for
  `BASIC_FORMAT` and `_STYLES`, the other upper-case names there), so a value is
  refused unless its upper-case form is a logging level name.

That last rule is the one place a save refuses a value the services start with, so
its Rule is marked `tolerated_at_start`. The first-boot bootstrap passes
`at_start=True`: its copy ranks below the environment, which the services read in its
place, so it refuses only a value some service cannot start with (for LOG_LEVEL, a
string whose upper-case form names something in `logging` that is not a level
number: `BASIC_FORMAT` or `_STYLES`). A save, whose file outranks the environment,
keeps the stricter rule, so the page shows the level the services use.

A value that is missing, null, or a string of white space only is not judged: the
services' config loader treats it as unset and reads the environment instead, and
whether a required setting may be unset is the save's own check (OPS-CONFIG-12).

AUTH_SECRET_KEY and AUTH_ALGORITHM are judged by app.auth_rules, AUTH_METHOD and the
OIDC_* settings by app.oidc_rules (OPS-CONFIG-23, OPS-CONFIG-35), so they have no rule
here. tests/test_setting_rules.py loads each reading service's own Settings on a table
of values for every schema key and holds the save's verdict equal to theirs, and the
bootstrap's verdict equal to whether every reader starts.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, ValidationError

from app.config_schema import CONFIG_SCHEMA
from app.oidc_rules import DEFAULTS as OIDC_JUDGED

# The settings another module judges.
JUDGED_ELSEWHERE = frozenset({"AUTH_SECRET_KEY", "AUTH_ALGORITHM", *OIDC_JUDGED})

# The level names setup_logging honours: logging's own table, read the way it reads
# LOG_LEVEL (getattr of the upper-cased value).
LOG_LEVEL_NAMES = frozenset(logging.getLevelNamesMapping())
LOG_LEVEL_MESSAGE = (
    "LOG_LEVEL must be a logging level name in any case: DEBUG, INFO, WARNING, ERROR, "
    "CRITICAL, NOTSET, WARN, or FATAL"
)


@dataclass(frozen=True)
class Rule:
    """What a setting's value must be: `kind` is text, integer, boolean, choice, or
    log_level; `ge` and `le` bound an integer, `options` a choice.

    `tolerated_at_start` marks a rule that refuses some values every service still
    starts with; the bootstrap (`at_start=True`) refuses only the values a service
    cannot start with for such a rule. Only LOG_LEVEL's rule is marked.
    """

    kind: str
    ge: int | None = None
    le: int | None = None
    options: tuple[str, ...] = ()
    tolerated_at_start: bool = False

    def message(self, key: str) -> str:
        if self.kind == "integer":
            if self.ge is not None and self.le is not None:
                return f"{key} must be a whole number from {self.ge} to {self.le}"
            if self.ge is not None:
                return f"{key} must be a whole number of at least {self.ge}"
            if self.le is not None:
                return f"{key} must be a whole number of at most {self.le}"
            return f"{key} must be a whole number"
        if self.kind == "boolean":
            return f"{key} must be true or false"
        if self.kind == "choice":
            return f"{key} must be one of " + ", ".join(self.options)
        if self.kind == "log_level":
            return LOG_LEVEL_MESSAGE
        return f"{key} must be text"


def rule_for(field: Mapping) -> Rule:
    """The rule a schema field's own type, options, and bounds declare."""
    key = field["key"]
    if key == "LOG_LEVEL":
        return Rule("log_level", tolerated_at_start=True)
    if field["type"] == "number":
        return Rule("integer", field.get("min"), field.get("max"))
    if field["type"] == "dropdown":
        if field["options"] == ["true", "false"]:
            return Rule("boolean")
        return Rule("choice", options=tuple(field["options"]))
    return Rule("text")


RULES = {f["key"]: rule_for(f) for f in CONFIG_SCHEMA if f["key"] not in JUDGED_ELSEWHERE}


def _adapter(rule: Rule) -> TypeAdapter | None:
    if rule.kind == "integer":
        return TypeAdapter(Annotated[int, Field(ge=rule.ge, le=rule.le)])
    if rule.kind == "boolean":
        return TypeAdapter(bool)
    if rule.kind == "choice":
        return TypeAdapter(Literal[rule.options])
    if rule.kind == "text":
        return TypeAdapter(str)
    return None


_ADAPTERS = {key: _adapter(rule) for key, rule in RULES.items()}


def _unset(value: object) -> bool:
    """True where the services' config loader falls through to the environment."""
    return value is None or (isinstance(value, str) and value.strip() == "")


def _log_level_starts(value: str) -> bool:
    """Whether setup_logging starts with `value`: it hands
    `getattr(logging, value.upper(), logging.INFO)` to `Logger.setLevel`, which raises
    for an attribute that is not a level number (`BASIC_FORMAT`, `_STYLES`)."""
    return isinstance(getattr(logging, value.upper(), logging.INFO), int)


def value_accepted(key: str, value: object, *, at_start: bool = False) -> bool:
    """Whether `value` saved for `key` passes its rule: by default the save's, a value
    every service reading `key` starts with and uses as given; with `at_start`, for a
    rule marked `tolerated_at_start`, only a value every such service starts with."""
    if _unset(value):
        return True
    rule = RULES[key]
    if rule.kind == "log_level":
        if not isinstance(value, str):
            return False
        if at_start and rule.tolerated_at_start:
            return _log_level_starts(value)
        return value.upper() in LOG_LEVEL_NAMES
    try:
        _ADAPTERS[key].validate_python(value)
    except ValidationError:
        return False
    return True


def value_errors(values: Mapping, *, at_start: bool = False) -> list[str]:
    """One message for each setting of `values` its rule refuses, in schema order;
    `at_start` as value_accepted takes it (the bootstrap passes True).

    Each starts with the key and never holds the value.
    """
    return [
        rule.message(key)
        for key, rule in RULES.items()
        if key in values and not value_accepted(key, values[key], at_start=at_start)
    ]
