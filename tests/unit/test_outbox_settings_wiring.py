"""Every settings class in a service's `app/config.py` that reads one of the four
outbox and stream settings declares it with herd_common's shared type, so one `.env`
value is refused by every such reader or by none (issue #1762).

`NATS_STREAM_MAX_AGE_SECONDS`, `OUTBOX_RELAY_TICK_SECONDS`, `OUTBOX_BATCH_SIZE`, and
`OUTBOX_RETENTION_SECONDS` are read by reservations, execution, and inventory (issue
#1945) from the same variables. Each has one type in herd_common (`SHARED`): a bound
in one service's Settings alone would let a value stop that service at startup while
the others start and run with it.

Two checks, nothing imported into this process:

RUNTIME. Each `services/*/app/config.py` is imported in a subprocess (each service's
package is named `app`, so two cannot share a process), with every spelling of the
four names removed from its environment (Settings read names case-insensitively).
Every `BaseSettings` subclass defined in that module is read: one at module level, and
one defined in the body of such a class, at any depth. Every field of each, inherited
ones included, that reads one of the four variables is found: by its name under the
class's `env_prefix`, or by a string `alias` or `validation_alias` (an `AliasChoices`
counts each string choice). The services that read each variable must be exactly
`READERS`, so a third reader fails until it is added there, and in each reader the
four readings must be the four fields of the class `Settings` and nothing else. Each
such field must have the shared type's annotation and constraint metadata exactly (a
field-level `Field(ge=...)`, an `Annotated` wrapper, or a copy with other bounds
changes the metadata), a default the shared type accepts as itself (Settings validate
their defaults, but a class can turn `validate_default` off), no `field_validator`
naming it or `"*"`, and its class no `model_validator`, since either could change the
value before or after the bound.

SOURCE. In each reader's `app/config.py`, a class-level annotation of each field
names the shared type as a bare name imported from its herd_common module under its
own name, so a local copy with the same bounds today (which the runtime check cannot
tell apart) does not drift when the shared type changes.

The self-tests run both checks on fixture modules in both directions: one that
passes, and one per refused shape.

Limits. Not seen: a variable read outside a `BaseSettings` class (`os.environ`); a
settings class defined in another module (imported into `app/config.py` or not), in a
function, or anywhere outside `services/*/app/config.py`; a nested model field read
through `env_nested_delimiter`; an `AliasPath`; and a value rewritten after load (a
property, a later assignment to the field). The source check reads only the
class-level annotations of module-level classes; an import of the module
(`from herd_common import outbox`, then `outbox.X`) is refused although it names the
same type (by decision, a false red).
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import textwrap
from functools import lru_cache
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SERVICES_DIR = REPO / "services"

# field name: (herd_common module, type name)
SHARED: dict[str, tuple[str, str]] = {
    "nats_stream_max_age_seconds": ("herd_common.jetstream", "StreamMaxAgeSeconds"),
    "outbox_relay_tick_seconds": ("herd_common.outbox", "OutboxRelayTickSeconds"),
    "outbox_batch_size": ("herd_common.outbox", "OutboxBatchSize"),
    "outbox_retention_seconds": ("herd_common.outbox", "OutboxRetentionSeconds"),
}

# The services that read the four variables. A new reader is added here once its
# Settings declare each with the shared type.
READERS = frozenset({"reservations", "execution", "inventory"})

_DUMMY_ENV = {
    "DATABASE_URL": "postgresql+asyncpg://dummy:dummy@dummy-host:5432/dummy",
    "SECRET_KEY": "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7",
}

_INSPECT = """
import importlib, inspect, json, sys
from pydantic import AliasChoices, TypeAdapter
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings
import app.config as module

shared = json.loads(sys.argv[1])


def settings_classes():
    # Every BaseSettings subclass defined in app/config.py: at module level, and in
    # the body of such a class, at any depth.
    seen, pending, out = set(), list(vars(module).values()), []
    while pending:
        value = pending.pop()
        if not (inspect.isclass(value) and issubclass(value, BaseSettings)):
            continue
        if value.__module__ != module.__name__ or value in seen:
            continue
        seen.add(value)
        out.append(value)
        pending.extend(vars(value).values())
    return sorted(out, key=lambda cls: cls.__qualname__)


def read_names(cls, name, field):
    names = []
    for alias in (field.validation_alias, field.alias):
        if isinstance(alias, str):
            names.append(alias.lower())
        elif isinstance(alias, AliasChoices):
            names.extend(c.lower() for c in alias.choices if isinstance(c, str))
    prefix = (cls.model_config.get("env_prefix") or "").lower()
    return names or [prefix + name.lower()]


found = []
for cls in settings_classes():
    decorators = cls.__pydantic_decorators__
    validated = set()
    for dec in decorators.field_validators.values():
        validated.update(dec.info.fields)
    for dec in getattr(decorators, "validators", {}).values():
        validated.update(dec.info.fields)
    for name, field in cls.model_fields.items():
        for variable in read_names(cls, name, field):
            if variable not in shared:
                continue
            module_name, type_name = shared[variable]
            kind = getattr(importlib.import_module(module_name), type_name)
            ref = FieldInfo.from_annotation(kind)
            problems = []
            if field.annotation is not ref.annotation or field.metadata != ref.metadata:
                problems.append("type")
            try:
                ok = TypeAdapter(kind).validate_python(field.default) == field.default
            except Exception:
                ok = False
            if not ok:
                problems.append("default")
            if name in validated or "*" in validated:
                problems.append("field validator")
            if decorators.model_validators:
                problems.append("model validator")
            found.append(
                {
                    "variable": variable,
                    "cls": cls.__qualname__,
                    "field": name,
                    "problems": problems,
                }
            )
print(json.dumps(found))
"""


def _inspect(service_dir: Path, tmp_path_text: str) -> list[dict]:
    # Settings read the environment case-insensitively, so every spelling of the four
    # names is removed.
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "VIRTUAL_ENV" and key.lower() not in SHARED
    }
    env.update(_DUMMY_ENV)
    env["HERD_CONFIG_FILE"] = os.path.join(tmp_path_text, "absent.json")
    result = subprocess.run(
        [sys.executable, "-c", _INSPECT, json.dumps(SHARED)],
        cwd=service_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, (
        f"could not inspect the Settings in {service_dir}:\n{result.stderr[-3000:]}"
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def _services() -> list[str]:
    return sorted(path.parent.parent.name for path in SERVICES_DIR.glob("*/app/config.py"))


@lru_cache(maxsize=None)
def _service_readings(service: str) -> tuple[tuple[str, str, str, tuple[str, ...]], ...]:
    found = _inspect(SERVICES_DIR / service, "/nonexistent-herd-config")
    return tuple((r["variable"], r["cls"], r["field"], tuple(r["problems"])) for r in found)


def _shared_imports(tree: ast.Module) -> dict[str, str]:
    """Local name to herd_common module, for `from <module> import <Type>` with no
    `as`, for each shared type; any other binding of a type's name is left out."""
    bound: dict[str, str] = {}
    wanted = {type_name: module for module, type_name in SHARED.values()}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.asname is None and wanted.get(alias.name) == node.module:
                    bound[alias.name] = node.module
    return bound


def source_findings(source: str) -> list[str]:
    """What the source check refuses in one config module's text."""
    tree = ast.parse(source)
    imported = _shared_imports(tree)
    rebound = {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name)
    } | {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    seen: dict[str, int] = {}
    findings: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for stmt in node.body:
            if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)):
                continue
            field = stmt.target.id.lower()
            if field not in SHARED:
                continue
            seen[field] = seen.get(field, 0) + 1
            type_name = SHARED[field][1]
            annotation = stmt.annotation
            if not (
                isinstance(annotation, ast.Name)
                and annotation.id == type_name
                and type_name in imported
                and type_name not in rebound
            ):
                findings.append(f"{field}: not annotated with {type_name} from {SHARED[field][0]}")
    for field in SHARED:
        if seen.get(field, 0) != 1:
            findings.append(f"{field}: declared {seen.get(field, 0)} times, expected once")
    return findings


# -- The repository -----------------------------------------------------------------


def test_the_services_are_discovered():
    assert READERS <= set(_services())
    assert len(_services()) >= 10


def test_exactly_the_readers_read_each_variable():
    readers: dict[str, set[str]] = {variable: set() for variable in SHARED}
    for service in _services():
        for variable, _cls, _field, _problems in _service_readings(service):
            readers[variable].add(service)
    assert readers == {variable: set(READERS) for variable in SHARED}


@pytest.mark.parametrize("service", sorted(READERS))
def test_every_reader_declares_each_variable_with_the_shared_type(service):
    readings = _service_readings(service)
    assert sorted((variable, cls, field) for variable, cls, field, _ in readings) == sorted(
        (name, "Settings", name) for name in SHARED
    )
    assert [(field, problems) for _, _, field, problems in readings if problems] == []


@pytest.mark.parametrize("service", sorted(READERS))
def test_every_reader_names_the_shared_type_in_its_source(service):
    source = (SERVICES_DIR / service / "app" / "config.py").read_text()
    assert source_findings(source) == []


# -- Self-tests: both checks on fixture modules, in both directions -----------------

_HEADER = """
from typing import Annotated
from herd_common.base_settings import HerdBaseSettings
from herd_common.jetstream import StreamMaxAgeSeconds
from herd_common.outbox import OutboxBatchSize, OutboxRelayTickSeconds, OutboxRetentionSeconds
from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
"""

_GOOD_FIELDS = """
    nats_stream_max_age_seconds: StreamMaxAgeSeconds = 7 * 24 * 3600
    outbox_relay_tick_seconds: OutboxRelayTickSeconds = 5.0
    outbox_batch_size: OutboxBatchSize = 100
    outbox_retention_seconds: OutboxRetentionSeconds = 7 * 24 * 3600
"""


def _module(fields: str, extra: str = "") -> str:
    return (
        _HEADER
        + "\n\nclass Settings(HerdBaseSettings):\n"
        + textwrap.dedent(fields).replace("\n", "\n    ")
        + "\n"
        + textwrap.indent(textwrap.dedent(extra), "    ")
        + "\n\nsettings = Settings()\n"
    )


def _good(**replace: str) -> str:
    fields = textwrap.dedent(_GOOD_FIELDS)
    for old, new in replace.items():
        fields = fields.replace(old, new)
    return fields


def _runtime(tmp_path: Path, source: str) -> list[tuple[str, str, str, tuple[str, ...]]]:
    app = tmp_path / "svc" / "app"
    app.mkdir(parents=True)
    (app / "__init__.py").write_text("")
    (app / "config.py").write_text(source)
    found = _inspect(app.parent, str(tmp_path))
    return [(r["variable"], r["cls"], r["field"], tuple(r["problems"])) for r in found]


def test_runtime_a_module_with_the_shared_types_passes(tmp_path):
    found = _runtime(tmp_path, _module(_good()))
    assert sorted(found) == sorted((name, "Settings", name, ()) for name in SHARED)


_RUNTIME_REFUSED = {
    "a local type with another bound": (
        _module(_good(**{"OutboxBatchSize = 100": "Annotated[int, Field(ge=0)] = 100"})),
        ("outbox_batch_size", "Settings", "outbox_batch_size", ("type",)),
    ),
    "a plain int": (
        _module(_good(**{"OutboxBatchSize = 100": "int = 100"})),
        ("outbox_batch_size", "Settings", "outbox_batch_size", ("type",)),
    ),
    "a field-level constraint": (
        _module(_good(**{"OutboxBatchSize = 100": "OutboxBatchSize = Field(100, ge=0)"})),
        ("outbox_batch_size", "Settings", "outbox_batch_size", ("type",)),
    ),
    "an Annotated wrapper": (
        _module(
            _good(
                **{
                    "OutboxRelayTickSeconds = 5.0": (
                        "Annotated[OutboxRelayTickSeconds, Field(le=10)] = 5.0"
                    )
                }
            )
        ),
        ("outbox_relay_tick_seconds", "Settings", "outbox_relay_tick_seconds", ("type",)),
    ),
    "a default outside the bound, with validate_default off": (
        _module(
            _good(**{"OutboxBatchSize = 100": "OutboxBatchSize = 0"}),
            'model_config = {"validate_default": False}',
        ),
        ("outbox_batch_size", "Settings", "outbox_batch_size", ("default",)),
    ),
    "a field validator": (
        _module(
            _good(),
            """
            @field_validator("outbox_retention_seconds")
            @classmethod
            def _v(cls, v):
                return v
            """,
        ),
        ("outbox_retention_seconds", "Settings", "outbox_retention_seconds", ("field validator",)),
    ),
    "a second field reading the variable through an alias": (
        _module(
            _good(),
            """
            other_age: int = Field(
                default=5, validation_alias=AliasChoices("x", "NATS_STREAM_MAX_AGE_SECONDS")
            )
            """,
        ),
        ("nats_stream_max_age_seconds", "Settings", "other_age", ("type",)),
    ),
    "a second settings class in the module, under a prefix": (
        _module(_good())
        + textwrap.dedent(
            """
            class OutboxTuning(BaseSettings):
                model_config = SettingsConfigDict(env_prefix="OUTBOX_")
                batch_size: int = 100
            """
        ),
        ("outbox_batch_size", "OutboxTuning", "batch_size", ("type",)),
    ),
    "a settings class nested in Settings, under a prefix": (
        _module(
            _good(),
            """
            class Inner(BaseSettings):
                model_config = SettingsConfigDict(env_prefix="OUTBOX_")
                batch_size: int = 100
            """,
        ),
        ("outbox_batch_size", "Settings.Inner", "batch_size", ("type",)),
    ),
}


@pytest.mark.parametrize("name", list(_RUNTIME_REFUSED))
def test_runtime_refuses_each_shape(tmp_path, name):
    source, expected = _RUNTIME_REFUSED[name]
    found = _runtime(tmp_path, source)
    assert expected in found
    assert [row for row in found if row[3] and row != expected] == []


def test_runtime_ignores_every_spelling_of_the_variables_in_the_environment(tmp_path, monkeypatch):
    """Settings read the environment case-insensitively; a lowercase or mixed-case
    copy of a refused value in the caller's environment does not reach the import."""
    for spelling in ("outbox_batch_size", "Outbox_Batch_Size", "OUTBOX_BATCH_SIZE"):
        monkeypatch.setenv(spelling, "0")
    found = _runtime(tmp_path, _module(_good()))
    assert sorted(found) == sorted((name, "Settings", name, ()) for name in SHARED)


def test_runtime_refuses_a_model_validator_on_every_field(tmp_path):
    source = _module(
        _good(),
        """
        @model_validator(mode="before")
        @classmethod
        def _m(cls, data):
            return data
        """,
    )
    found = _runtime(tmp_path, source)
    assert sorted(found) == sorted(
        (name, "Settings", name, ("model validator",)) for name in SHARED
    )


def test_runtime_a_wildcard_field_validator_counts_for_every_field(tmp_path):
    source = _module(
        _good(),
        """
        @field_validator("*")
        @classmethod
        def _v(cls, v):
            return v
        """,
    )
    found = _runtime(tmp_path, source)
    assert sorted(found) == sorted(
        (name, "Settings", name, ("field validator",)) for name in SHARED
    )


def test_source_a_module_with_the_shared_types_passes():
    assert source_findings(_module(_good())) == []


_SOURCE_REFUSED = {
    "a local copy with the same bound": (
        _module(_good(**{"OutboxBatchSize = 100": "_Copy = 100"})).replace(
            "\n\nclass Settings", "\n_Copy = Annotated[int, Field(ge=1)]\n\nclass Settings"
        ),
        ["outbox_batch_size: not annotated with OutboxBatchSize from herd_common.outbox"],
    ),
    "an import under another name": (
        _module(_good(**{"OutboxBatchSize = 100": "Batch = 100"})).replace(
            "import OutboxBatchSize,", "import OutboxBatchSize as Batch,"
        ),
        ["outbox_batch_size: not annotated with OutboxBatchSize from herd_common.outbox"],
    ),
    "the type from the wrong module": (
        _module(_good()).replace(
            "from herd_common.jetstream import StreamMaxAgeSeconds",
            "from herd_common.outbox import StreamMaxAgeSeconds",
        ),
        [
            "nats_stream_max_age_seconds: not annotated with StreamMaxAgeSeconds "
            "from herd_common.jetstream"
        ],
    ),
    "the type name rebound": (
        _module(_good()) + "\nOutboxRetentionSeconds = float\n",
        [
            "outbox_retention_seconds: not annotated with OutboxRetentionSeconds "
            "from herd_common.outbox"
        ],
    ),
    "a field declared twice": (
        _module(_good() + "outbox_batch_size: OutboxBatchSize = 50\n"),
        ["outbox_batch_size: declared 2 times, expected once"],
    ),
    "a field missing": (
        _module(_good(**{"outbox_batch_size: OutboxBatchSize = 100": ""})),
        ["outbox_batch_size: declared 0 times, expected once"],
    ),
}


@pytest.mark.parametrize("name", list(_SOURCE_REFUSED))
def test_source_refuses_each_shape(name):
    source, expected = _SOURCE_REFUSED[name]
    assert source_findings(source) == expected
