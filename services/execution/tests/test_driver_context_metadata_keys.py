"""What a driver receives for a template field keyed like a name its context reserves (#1785).

The execution service writes a template's fields into a driver's context first, as
`HERD_<key>`, and names of its own after them; the sandbox then copies the context
into the child's environment upper-cased, beside variables of its own. Inventory
refuses such a key when a template adds one (INV-TPL-5, `herd_common.driver_context`).
A template stored before that rule keeps its key, and these tests pin what the driver
then receives (docs/DRIVERS.md, Execution metadata):

- a field spelled exactly like a key the builder writes: the context holds the
  builder's value (`device_id`; on a recipe also `secret_<key>` when the hypervisor's
  secret has that key);
- any other spelling of a reserved name (`Device_Id`), the name of a variable the
  sandbox sets, a name the builder does not write, or a `secret_<key>` with no such
  secret key: the field's value is in the context file under its own spelling;
- the child's environment variable of a name the builder writes, or of a sandbox
  variable, in any spelling, holds the builder's or the sandbox's value, also when the
  field is password-typed.

Each builder returns a `DriverContext` that names the keys it wrote on that call
(`written`). The password exclusion (`driver_sandbox.withheld_context_keys`) matches a
field's entry in any case and never removes a value the context builder wrote: it
keeps an entry out of the child's environment, and masks it in a run's stored input,
when its key matches a password key (or a recipe's secret entry) in any case and the
builder did not write it. `written` means written by the builder and untouched since:
every method that changes a `DriverContext`'s entries drops the keys it touched, and
the tests find those methods by calling each method of `dict` itself. The
before-and-after matrix below holds the functions as they were before this rule
(`_main_*`, copied verbatim, labelled) against the current ones for every combination
it enumerates, and a second one adds letters whose case mapping is not one to one,
values that are None, empty, or a list, three spellings at once, and stored keys with
no template field.

The parity tests read the names from the code. An AST scan of `app/` lists every
`HERD_` key written into a dict (an assignment to a subscript, a dict literal key, a
dict comprehension key, a keyword argument, `setdefault`), resolving module-level and
function-local string names (plain or annotated assignments), f-strings, and `+`
concatenation, and fails when one is written outside `build_context`,
`_build_recipe_context`, the sandbox's own environment in `execute_driver_method`,
package validation's stand-in context (which holds no template field), or a place
`NOT_A_DRIVER_CONTEXT` lists with its reason. So a key a caller adds after a builder
returns fails. `RESERVED_FIELD_KEYS` must then EQUAL the names the builders and the
sandbox write, a write on some inputs only included (the per-secret entries are the
dynamic-only prefix instead); real calls and a real child spawn must agree with the
scan. Whether a builder writes a name on a given call does not decide the exclusion:
the builder reports what it wrote on that call, and a name it did not write stays
excluded (`test_a_builder_without_its_optional_inputs_excludes_every_name_it_did_not_write`).

Limits: a key the scan cannot resolve to text is not seen: one computed from data at
run time, one merged in from a dict built outside `app/`, and one built with `%`
formatting or `str.format` (`"HERD_%s" % "extra"`, `"HERD_{}".format("extra")`). A key
without the `HERD_` prefix is out of scope: no field can produce one, since every field
arrives prefixed; the sandbox's `dry_run` is the one such key.
"""

import ast
import copy
import json
import pickle
import uuid
from pathlib import Path

import pytest
from app.services import driver_sandbox
from app.services import execution_service as execution_service_module
from app.services.driver_sandbox import (
    DriverContext,
    context_to_env_vars,
    execute_driver_method,
)
from app.services.execution_service import (
    build_context,
    extract_password_keys,
    redact_context_for_logging,
)
from app.services.nats_consumer import _build_recipe_context
from herd_common.driver_context import (
    RESERVED_DYNAMIC_FIELD_KEY_PREFIX,
    RESERVED_FIELD_KEYS,
)

_DEVICE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_RESERVATION_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b1")
_DEVICE = {"name": "sw-1", "connection_type": "Layer 2 Switch"}
_HYPERVISOR = {"endpoint": "https://pve.example:8006", "hypervisor_type": "proxmox"}
_SECRET_KEY = "token"
_SECRET_VALUE = "secret-value"
_FIELD_VALUE = "value-stored-on-the-device"
_MASK = "***REDACTED***"

# Returns the context it was given and the HERD_ variables of its environment.
_ECHO_DRIVER = """
import os


class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        env = {k: v for k, v in os.environ.items() if k.startswith("HERD_")}
        return {"context": self.context, "env": env}
"""


def _device_context(field_data: dict) -> DriverContext:
    return build_context(
        {**_DEVICE, "field_data": field_data}, _DEVICE_ID, _USER_ID, _RESERVATION_ID
    )


def _recipe_context(fields: list[dict], secret: dict | None = None) -> tuple[dict, set[str]]:
    return _build_recipe_context(
        {"sections": [{"name": "S", "fields": fields}]},
        _HYPERVISOR,
        {_SECRET_KEY: _SECRET_VALUE} if secret is None else secret,
        "request-1",
        str(_RESERVATION_ID),
        str(_USER_ID),
    )


def _names(context: dict) -> list[str]:
    return sorted(key.removeprefix("HERD_") for key in context)


DEVICE_METADATA_NAMES = _names(_device_context({}))
RECIPE_METADATA_NAMES = _names(_recipe_context([])[0])


def _mixed_case(name: str) -> str:
    """`device_id` to `Device_Id`: neither the builder's spelling nor all upper case."""
    return "_".join(part.capitalize() for part in name.split("_"))


def _spawn(tmp_path, monkeypatch, context: dict, password_keys=None) -> tuple[dict, dict]:
    """Run the echo driver in a real child; return (env Popen got, driver output)."""
    real_popen = driver_sandbox.subprocess.Popen
    seen: list[dict] = []

    def spy(cmd, *args, **kwargs):
        seen.append(dict(kwargs["env"]))
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(driver_sandbox.subprocess, "Popen", spy)
    driver_dir = tmp_path / f"driver_{len(list(tmp_path.iterdir()))}"
    driver_dir.mkdir()
    (driver_dir / "driver.py").write_text(_ECHO_DRIVER)
    result = execute_driver_method(
        str(driver_dir), "login", context, timeout=20, password_keys=password_keys
    )
    assert result["success"] is True, result
    [env] = seen
    return env, result["output"]


def _sandbox_variable_names(tmp_path, monkeypatch) -> list[str]:
    """The child's HERD_ variables that no context key put there, without the prefix."""
    env, _ = _spawn(tmp_path, monkeypatch, {})
    return sorted(key.removeprefix("HERD_") for key in env if key.startswith("HERD_"))


def _password_template(*keys: str) -> dict:
    return {"sections": [{"name": "S", "fields": [{"key": k, "type": "password"} for k in keys]}]}


# --- the stored-template outcome -------------------------------------------------


@pytest.mark.parametrize("name", DEVICE_METADATA_NAMES)
def test_a_field_keyed_like_device_metadata_reaches_the_driver_as_the_metadata(name):
    metadata = _device_context({})[f"HERD_{name}"]
    context = _device_context({name: _FIELD_VALUE})
    assert context[f"HERD_{name}"] == metadata != _FIELD_VALUE
    metadata_env = context_to_env_vars(_device_context({}))[f"HERD_{name.upper()}"]
    assert context_to_env_vars(context)[f"HERD_{name.upper()}"] == metadata_env


@pytest.mark.parametrize("spell", [str.upper, _mixed_case], ids=["upper", "mixed"])
@pytest.mark.parametrize("name", DEVICE_METADATA_NAMES)
def test_a_field_keyed_like_device_metadata_in_upper_case_loses_in_the_child_environment(
    name, spell
):
    """Another spelling (`DEVICE_ID`, `Device_Id`) keeps the field's value in the
    context file under its own key, but the environment holds one variable for the
    two, and it is the metadata's."""
    field_key = spell(name)
    context = _device_context({field_key: _FIELD_VALUE})
    assert context[f"HERD_{field_key}"] == _FIELD_VALUE
    metadata_env = context_to_env_vars(_device_context({}))[f"HERD_{name.upper()}"]
    assert context_to_env_vars(context)[f"HERD_{name.upper()}"] == metadata_env != _FIELD_VALUE


def test_the_metadata_holds_the_variable_when_an_exact_field_is_followed_by_another_spelling():
    """`device_id` then `DEVICE_ID` in the field data: the builder's entry keeps the
    first field's position in the context, and is still the one the variable holds."""
    context = _device_context({"device_id": "first", "DEVICE_ID": _FIELD_VALUE})
    assert list(context).index("HERD_device_id") < list(context).index("HERD_DEVICE_ID")
    assert context_to_env_vars(context)["HERD_DEVICE_ID"] == str(_DEVICE_ID)


def test_the_recipe_context_writes_a_secret_entry_per_secret_key():
    assert f"secret_{_SECRET_KEY}" in RECIPE_METADATA_NAMES


@pytest.mark.parametrize("name", RECIPE_METADATA_NAMES)
def test_a_field_keyed_like_recipe_metadata_reaches_the_recipe_as_the_metadata(name):
    metadata = _recipe_context([])[0][f"HERD_{name}"]
    context, _ = _recipe_context([{"key": name, "type": "string", "default": _FIELD_VALUE}])
    assert context[f"HERD_{name}"] == metadata != _FIELD_VALUE


def test_a_secret_named_field_reaches_the_recipe_with_its_own_value_without_that_secret_key():
    """`secret_token` loses to the secret only when the hypervisor's secret has `token`."""
    field = {"key": f"secret_{_SECRET_KEY}", "type": "string", "default": _FIELD_VALUE}
    with_secret, _ = _recipe_context([field])
    without_secret, secret_keys = _recipe_context([field], secret={"other": "x"})
    assert with_secret[f"HERD_secret_{_SECRET_KEY}"] == _SECRET_VALUE
    assert without_secret[f"HERD_secret_{_SECRET_KEY}"] == _FIELD_VALUE
    assert f"HERD_secret_{_SECRET_KEY}" not in secret_keys


def test_another_spelling_of_a_secret_entry_is_kept_out_of_the_environment():
    """`SECRET_TOKEN` is a field of its own, not the secret entry, but it matches the
    secret entry's key in another case: its entry is kept out of the environment and
    masked in the stored input, like the secret's."""
    fields = [{"key": "SECRET_TOKEN", "type": "string", "default": _FIELD_VALUE}]
    context, secret_keys = _recipe_context(fields)
    password_keys = extract_password_keys({"sections": [{"fields": fields}]}, context) | secret_keys
    env = context_to_env_vars(context, exclude=password_keys)
    assert "HERD_SECRET_TOKEN" not in env
    assert {_FIELD_VALUE, _SECRET_VALUE}.isdisjoint(env.values())
    stored = redact_context_for_logging(context, password_keys)
    assert stored["HERD_SECRET_TOKEN"] == stored[f"HERD_secret_{_SECRET_KEY}"] == _MASK
    assert context["HERD_SECRET_TOKEN"] == _FIELD_VALUE


def test_a_reserved_name_the_builder_does_not_write_collides_with_nothing():
    """`request_id` is written only into a recipe's context: on a device the field's
    value is in the context and the environment."""
    context = _device_context({"request_id": _FIELD_VALUE, "Hypervisor_Type": "x"})
    env = context_to_env_vars(context)
    assert (context["HERD_request_id"], env["HERD_REQUEST_ID"]) == (_FIELD_VALUE, _FIELD_VALUE)
    assert (context["HERD_Hypervisor_Type"], env["HERD_HYPERVISOR_TYPE"]) == ("x", "x")


def test_a_field_keyed_like_a_sandbox_variable_keeps_its_value_in_the_context(
    tmp_path, monkeypatch
):
    """No builder writes these names into the context, so the field's value is what
    the context file holds; the child's variable is the sandbox's own (CFG-SBX-3)."""
    names = [name.lower() for name in _sandbox_variable_names(tmp_path, monkeypatch)]
    context = _device_context({name: _FIELD_VALUE for name in names})
    env, output = _spawn(tmp_path, monkeypatch, context)
    for name in names:
        assert output["context"][f"HERD_{name}"] == _FIELD_VALUE
        assert env[f"HERD_{name.upper()}"] != _FIELD_VALUE


def test_a_context_key_named_like_a_sandbox_variable_never_replaces_it(tmp_path, monkeypatch):
    """CFG-SBX-3: the sandbox's own variables are set after the context's. The driver
    still receives the field's value in its context."""
    names = _sandbox_variable_names(tmp_path, monkeypatch)
    assert names, "the sandbox sets no HERD_ variable of its own"
    baseline, _ = _spawn(tmp_path, monkeypatch, {})
    context = {f"HERD_{name.lower()}": _FIELD_VALUE for name in names}
    env, output = _spawn(tmp_path, monkeypatch, context)
    replaced = [name for name in names if env[f"HERD_{name}"] == _FIELD_VALUE]
    assert replaced == [], f"a context key replaced the sandbox's own variable: {replaced}"
    assert env["HERD_SANDBOX_RLIMITS"] == baseline["HERD_SANDBOX_RLIMITS"]
    assert env["HERD_TRANSCRIPT_PATH"] == output["env"]["HERD_TRANSCRIPT_PATH"]
    assert {key: output["context"][key] for key in context} == context


# --- a password-typed stored field never removes metadata from the child ---------


@pytest.mark.parametrize(
    "spell", [str.lower, str.upper, _mixed_case], ids=["exact", "upper", "mixed"]
)
@pytest.mark.parametrize("name", DEVICE_METADATA_NAMES)
def test_a_password_field_named_like_device_metadata_keeps_the_metadata_in_the_child(
    tmp_path, monkeypatch, name, spell
):
    """The exclusion drops the field's own entry, never the metadata's variable."""
    field_key = spell(name)
    metadata = _device_context({})
    context = _device_context({field_key: _FIELD_VALUE})
    password_keys = extract_password_keys(_password_template(field_key), context)
    env, output = _spawn(tmp_path, monkeypatch, context, password_keys)
    expected = context_to_env_vars({f"HERD_{name}": metadata[f"HERD_{name}"]})
    assert env[f"HERD_{name.upper()}"] == expected[f"HERD_{name.upper()}"]
    assert _FIELD_VALUE not in env.values()
    if field_key != name:
        assert output["context"][f"HERD_{field_key}"] == _FIELD_VALUE
        assert redact_context_for_logging(context, password_keys)[f"HERD_{field_key}"] == _MASK
    else:
        assert redact_context_for_logging(context, password_keys) == context


@pytest.mark.parametrize(
    "name", [f"HERD_{n}" for n in RECIPE_METADATA_NAMES if not n.startswith("secret_")]
)
def test_a_password_field_named_like_recipe_metadata_keeps_the_metadata_in_the_child(
    tmp_path, monkeypatch, name
):
    field_key = name.removeprefix("HERD_")
    context, secret_keys = _recipe_context(
        [{"key": field_key, "type": "password", "default": _FIELD_VALUE}]
    )
    password_keys = extract_password_keys(_password_template(field_key), context) | secret_keys
    env, _ = _spawn(tmp_path, monkeypatch, context, password_keys)
    assert env[name.upper()] == context_to_env_vars({name: context[name]})[name.upper()]
    assert _FIELD_VALUE not in env.values()
    assert redact_context_for_logging(context, password_keys)[name] == context[name]


def test_a_password_field_the_builder_does_not_write_stays_out_of_the_child(tmp_path, monkeypatch):
    """A device's `request_id` is not device metadata: its value is the field's, a
    credential, and stays redacted and out of the environment."""
    context = _device_context({"request_id": _FIELD_VALUE})
    password_keys = extract_password_keys(_password_template("request_id"), context)
    assert password_keys == {"HERD_request_id"}
    env, output = _spawn(tmp_path, monkeypatch, context, password_keys)
    assert "HERD_REQUEST_ID" not in env
    assert output["context"]["HERD_request_id"] == _FIELD_VALUE
    assert redact_context_for_logging(context, password_keys)["HERD_request_id"] == _MASK


# --- the password exclusion matches in any case: the headline cases, real children ---


def test_a_device_field_spelled_otherwise_than_its_password_template_field_stays_out_of_the_child(
    tmp_path, monkeypatch
):
    """Template field `Password` (password-typed), stored value under `password`: the
    child's environment holds no copy of the value, the stored input masks it, the
    driver finds it in its context file, and the metadata is all carried."""
    context = _device_context({"password": _FIELD_VALUE})
    password_keys = extract_password_keys(_password_template("Password"), context)
    env, output = _spawn(tmp_path, monkeypatch, context, password_keys)
    assert _FIELD_VALUE not in env.values()
    assert "HERD_PASSWORD" not in env
    assert output["context"]["HERD_password"] == _FIELD_VALUE
    assert redact_context_for_logging(context, password_keys)["HERD_password"] == _MASK
    for key in context.written:
        assert env[key.upper()] == context_to_env_vars({key: context[key]})[key.upper()]


def test_a_recipe_field_spelled_like_a_password_field_or_a_secret_stays_out_of_the_child(
    tmp_path, monkeypatch
):
    """A text field `PASSWORD` beside the password field `password`, and a text field
    `SECRET_TOKEN` beside the secret entry `secret_token`: none of the three values is
    in the child's environment, all are masked in the stored input, and the metadata
    is all carried."""
    values = {"password": "pw-value", "PASSWORD": "text-value", "SECRET_TOKEN": "other-value"}
    fields = [
        {"key": "password", "type": "password", "default": values["password"]},
        {"key": "PASSWORD", "type": "string", "default": values["PASSWORD"]},
        {"key": "SECRET_TOKEN", "type": "string", "default": values["SECRET_TOKEN"]},
    ]
    context, secret_keys = _recipe_context(fields)
    password_keys = extract_password_keys({"sections": [{"fields": fields}]}, context) | secret_keys
    env, output = _spawn(tmp_path, monkeypatch, context, password_keys)
    assert {*values.values(), _SECRET_VALUE}.isdisjoint(env.values())
    stored = redact_context_for_logging(context, password_keys)
    for key in values:
        assert output["context"][f"HERD_{key}"] == values[key]
        assert stored[f"HERD_{key}"] == _MASK
    for key in context.written:
        assert env[key.upper()] == context_to_env_vars({key: context[key]})[key.upper()]


# --- what each builder reports it wrote ---------------------------------------------

_CANDIDATE_NAMES = sorted(RESERVED_FIELD_KEYS | {"password", f"secret_{_SECRET_KEY}"})


def _minimal_device(field_data: dict) -> DriverContext:
    """build_context with every optional input missing or None."""
    return build_context({"field_data": field_data}, _DEVICE_ID, _USER_ID, None)


def _minimal_recipe(fields: list[dict]) -> tuple[dict, set[str]]:
    """_build_recipe_context with every optional input missing or None."""
    return _build_recipe_context(
        {"sections": [{"fields": fields}]}, {}, None, "request-1", "res-1", "user-1"
    )


def _password_fields(name: str, value: str) -> list[dict]:
    return [{"key": name, "type": "password", "default": value}]


@pytest.mark.parametrize("builder", ["device", "recipe"])
def test_a_builder_without_its_optional_inputs_excludes_every_name_it_did_not_write(builder):
    """Each builder called with every optional input None or missing: a password
    field named like each candidate name the context does not hold without fields
    (read from the context, not from what the builder reports) stays out of the
    environment and masked. The names it did write are exactly what it reports."""
    if builder == "device":
        bare = _minimal_device({})

        def build(name):
            context = _minimal_device({name: _FIELD_VALUE})
            return context, extract_password_keys(_password_template(name), context)

    else:
        bare, _ = _minimal_recipe([])

        def build(name):
            fields = _password_fields(name, _FIELD_VALUE)
            context, secret_keys = _minimal_recipe(fields)
            return context, extract_password_keys(
                {"sections": [{"fields": fields}]}, context
            ) | secret_keys

    assert bare.written == set(bare)
    not_written = [n for n in _CANDIDATE_NAMES if f"HERD_{n}" not in bare]
    assert not_written, "every candidate name is written"
    for name in not_written:
        context, password_keys = build(name)
        assert context[f"HERD_{name}"] == _FIELD_VALUE
        assert f"HERD_{name}" not in context.written
        assert _FIELD_VALUE not in context_to_env_vars(context, exclude=password_keys).values()
        assert redact_context_for_logging(context, password_keys)[f"HERD_{name}"] == _MASK


def test_a_recipe_never_reports_a_secret_entry_as_written():
    """The written keys are exactly the metadata names, none of them a secret entry,
    and each secret entry is kept out of the environment and masked."""
    secret = {_SECRET_KEY: _SECRET_VALUE, "pw": "second-secret-value"}
    context, secret_keys = _recipe_context([], secret=secret)
    assert secret_keys == {f"HERD_secret_{_SECRET_KEY}", "HERD_secret_pw"}
    assert context.written == {
        f"HERD_{n}" for n in RECIPE_METADATA_NAMES if not n.startswith("secret_")
    }
    assert not [key for key in context.written if key.startswith("HERD_secret_")]
    env = context_to_env_vars(context, exclude=secret_keys)
    assert set(secret.values()).isdisjoint(env.values())
    stored = redact_context_for_logging(context, secret_keys)
    assert {stored[key] for key in secret_keys} == {_MASK}


def test_a_dry_run_copy_keeps_what_the_builder_wrote(tmp_path, monkeypatch):
    """execute_driver_method copies the context to add `dry_run`; the copy still names
    the builder's keys, so a password field spelled like metadata does not remove it."""
    context = _device_context({"Device_Id": _FIELD_VALUE})
    password_keys = extract_password_keys(_password_template("Device_Id"), context)
    real_popen = driver_sandbox.subprocess.Popen
    seen: list[dict] = []

    def spy(cmd, *args, **kwargs):
        seen.append(dict(kwargs["env"]))
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(driver_sandbox.subprocess, "Popen", spy)
    (tmp_path / "driver.py").write_text(_ECHO_DRIVER)
    result = execute_driver_method(
        str(tmp_path),
        "login",
        context,
        timeout=20,
        dry_run=True,
        driver_metadata={"supports_dry_run": True},
        password_keys=password_keys,
    )
    assert result["success"] is True, result
    [env] = seen
    assert env["HERD_DEVICE_ID"] == str(_DEVICE_ID)
    assert _FIELD_VALUE not in env.values()
    assert result["output"]["context"]["dry_run"] is True


# --- `written` means written by the builder and untouched since -----------------------

_PROBE_ARGS = (
    (),
    ("HERD_a",),
    ("HERD_c",),
    ("HERD_a", 9),
    ("HERD_c", 9),
    ({"HERD_a": 9},),
    ([("HERD_c", 9)],),
)
_PROBE_KWARGS = ({}, {"HERD_c": 9})


def _mutating_dict_methods() -> set[str]:
    """Every method of `dict` itself that changes a dict's entries, found by calling
    each one on a plain dict with a range of arguments, not from a list."""
    found = set()
    for name, attribute in vars(dict).items():
        if not callable(attribute):
            continue
        for args in _PROBE_ARGS:
            for kwargs in _PROBE_KWARGS:
                probe = {"HERD_a": 1, "HERD_b": 2}
                before = list(probe.items())
                try:
                    getattr(probe, name)(*args, **kwargs)
                except (TypeError, KeyError, AttributeError, ValueError):
                    pass
                if list(probe.items()) != before:
                    found.add(name)
    return found


_MUTATING = sorted(_mutating_dict_methods())
_KEY = "HERD_device_name"


def _with_key() -> DriverContext:
    return _device_context({})


def _without_key() -> DriverContext:
    """A device context without `_KEY` whose `written` still names it."""
    context = _device_context({})
    return DriverContext({k: v for k, v in context.items() if k != _KEY}, written=context.written)


def _set_item(context):
    context[_KEY] = _FIELD_VALUE


def _ior(context):
    context |= {_KEY: _FIELD_VALUE}


def _delete(context):
    del context[_KEY]


# Method name to (context factory, calls, keys each call touches; None for all of them).
_WRITES_AFTER_THE_BUILDER = {
    "__setitem__": (_with_key, [_set_item], {_KEY}),
    "update": (
        _with_key,
        [
            lambda c: c.update({_KEY: _FIELD_VALUE}),
            lambda c: c.update([(_KEY, _FIELD_VALUE)]),
            lambda c: c.update(**{_KEY: _FIELD_VALUE}),
        ],
        {_KEY},
    ),
    "__ior__": (_with_key, [_ior], {_KEY}),
    "setdefault": (_without_key, [lambda c: c.setdefault(_KEY, _FIELD_VALUE)], {_KEY}),
    "__delitem__": (_with_key, [_delete], {_KEY}),
    "pop": (_with_key, [lambda c: c.pop(_KEY), lambda c: c.pop(_KEY, None)], {_KEY}),
    "popitem": (_with_key, [lambda c: c.popitem()], {"HERD_user_id"}),
    "clear": (_with_key, [lambda c: c.clear()], None),
    "__init__": (_with_key, [lambda c: c.__init__({_KEY: _FIELD_VALUE})], None),
}


def test_every_method_that_changes_a_dict_is_one_the_context_overrides():
    """A method `dict` gains, or one this list misses, fails here until `DriverContext`
    overrides it to keep `written` true."""
    assert {"__setitem__", "update", "__delitem__", "pop", "clear"} <= set(_MUTATING)
    assert [name for name in _MUTATING if name not in vars(DriverContext)] == []
    assert [name for name in _MUTATING if name not in _WRITES_AFTER_THE_BUILDER] == []


@pytest.mark.parametrize("method", _MUTATING)
def test_a_write_after_the_builder_returns_drops_the_key_from_written(method):
    """The key the call wrote or removed is no longer named as the builder's, every
    other one still is; a value written under it is withheld like a field's."""
    make, calls, touched = _WRITES_AFTER_THE_BUILDER[method]
    for call in calls:
        context = make()
        before = context.written
        assert touched is None or touched <= before
        call(context)
        assert context.written == (frozenset() if touched is None else before - touched)
        if context.get(_KEY) == _FIELD_VALUE:
            password_keys = {_KEY.upper()}
            assert _FIELD_VALUE not in context_to_env_vars(context, password_keys).values()
            assert redact_context_for_logging(context, password_keys)[_KEY] == _MASK


def test_a_call_that_writes_nothing_keeps_written():
    context = _device_context({})
    written = context.written
    context.setdefault(_KEY, _FIELD_VALUE)
    context.pop("HERD_absent", None)
    context.update({})
    context |= {}
    for read in (context.get, context.__contains__, context.__getitem__):
        read(_KEY)
    assert context.written == written
    assert context[_KEY] == _DEVICE["name"]


def test_a_copy_is_plain_or_keeps_written_as_documented():
    """`.copy()`, `{**ctx}`, and `ctx | other` give a plain dict (so no `written`);
    `copy.copy`, `copy.deepcopy`, and a pickle round trip keep `written`, and a write
    to the copy leaves the original's `written` as it was. The sandbox's dry-run copy
    is `test_a_dry_run_copy_keeps_what_the_builder_wrote`."""
    context = _device_context({"Device_Id": _FIELD_VALUE})
    for plain in (context.copy(), {**context}, context | {}, {} | context):
        assert type(plain) is dict
        assert plain == context
    for kept in (copy.copy(context), copy.deepcopy(context), pickle.loads(pickle.dumps(context))):
        assert type(kept) is DriverContext
        assert list(kept.items()) == list(context.items())
        assert kept.written == context.written
        kept[_KEY] = _FIELD_VALUE
        assert _KEY in context.written
        assert context[_KEY] == _DEVICE["name"]


# --- before and after: the exclusion only adds protection ---------------------------
#
# REFERENCE IMPLEMENTATIONS: the builders and the three functions as they were on main
# before #1785 (copied verbatim, renamed `_main_*`). They are the "before" of the
# matrix below; nothing in `app/` calls them.


def _main_build_context(device_data, device_id, user_id, reservation_id=None):
    context = {}
    field_data = device_data.get("field_data", {})
    for key, value in field_data.items():
        context[f"HERD_{key}"] = value

    context["HERD_device_id"] = str(device_id)
    context["HERD_device_name"] = device_data.get("name", "")
    context["HERD_connection_type"] = device_data.get("connection_type", "")
    context["HERD_reservation_id"] = str(reservation_id) if reservation_id else None
    context["HERD_user_id"] = str(user_id)

    return context


def _main_build_recipe_context(
    template, hypervisor, secret_data, request_id, reservation_id, user_id
):
    context: dict = {}
    for section in template.get("sections", []):
        for field in section.get("fields", []):
            key = field.get("key")
            if key is None:
                continue
            context[f"HERD_{key}"] = field.get("default")

    context["HERD_hypervisor_endpoint"] = hypervisor.get("endpoint")
    context["HERD_hypervisor_type"] = hypervisor.get("hypervisor_type")
    context["HERD_request_id"] = str(request_id)
    context["HERD_reservation_id"] = str(reservation_id)
    context["HERD_user_id"] = str(user_id)

    secret_keys: set[str] = set()
    for key, value in (secret_data or {}).items():
        ctx_key = f"HERD_secret_{key}"
        context[ctx_key] = value
        secret_keys.add(ctx_key)
    return context, secret_keys


def _main_extract_password_keys(template_data):
    keys = set()
    for section in template_data.get("sections", []):
        for field in section.get("fields", []):
            if field.get("type") == "password":
                keys.add(f"HERD_{field['key']}")
    return keys


def _main_redact_context_for_logging(context, password_keys):
    redacted = {}
    for key, value in context.items():
        if key in password_keys:
            redacted[key] = "***REDACTED***"
        else:
            redacted[key] = value
    return redacted


def _main_context_to_env_vars(context, exclude=None):
    excluded_upper = {k.upper() for k in (exclude or set())}
    env_vars: dict[str, str] = {}
    for key, value in context.items():
        env_key = key.upper()
        if env_key in excluded_upper:
            continue
        if value is None:
            env_vars[env_key] = ""
        elif isinstance(value, bool):
            env_vars[env_key] = str(value).lower()
        elif isinstance(value, (int, float)):
            env_vars[env_key] = str(value)
        elif isinstance(value, str):
            env_vars[env_key] = value
        else:
            env_vars[env_key] = json.dumps(value, default=str)
    return env_vars


# --- end of the reference implementations ---

_SPELLINGS = {"exact": str.lower, "upper": str.upper, "mixed": _mixed_case}
_TYPES = ("password", "string")
_FIRST_VALUE = "first-field-value"
_SECOND_VALUE = "second-field-value"


def _seconds(first_spelling: str):
    """No second field, or one more spelling of the same name, of either type."""
    yield None
    for spelling in _SPELLINGS:
        if spelling != first_spelling:
            for field_type in _TYPES:
                yield spelling, field_type


def _device_cases(name: str):
    for t_spell in _SPELLINGS:
        for f_spell in _SPELLINGS:
            for field_type in _TYPES:
                for second in _seconds(t_spell):
                    for minimal in (False, True):
                        fields = [{"key": _SPELLINGS[t_spell](name), "type": field_type}]
                        field_data = {_SPELLINGS[f_spell](name): _FIRST_VALUE}
                        if second is not None:
                            key = _SPELLINGS[second[0]](name)
                            fields.append({"key": key, "type": second[1]})
                            field_data.setdefault(key, _SECOND_VALUE)
                        device = (
                            {"field_data": field_data}
                            if minimal
                            else {
                                **_DEVICE,
                                "field_data": field_data,
                            }
                        )
                        args = (device, _DEVICE_ID, _USER_ID, None if minimal else _RESERVATION_ID)
                        template = {"sections": [{"name": "S", "fields": fields}]}
                        case = (t_spell, f_spell, field_type, second, minimal)
                        yield case, args, template


def _recipe_cases(name: str):
    for t_spell in _SPELLINGS:
        for field_type in _TYPES:
            for second in _seconds(t_spell):
                for minimal in (False, True):
                    for secret in ({_SECRET_KEY: _SECRET_VALUE}, None):
                        fields = [
                            {
                                "key": _SPELLINGS[t_spell](name),
                                "type": field_type,
                                "default": _FIRST_VALUE,
                            }
                        ]
                        if second is not None:
                            fields.append(
                                {
                                    "key": _SPELLINGS[second[0]](name),
                                    "type": second[1],
                                    "default": _SECOND_VALUE,
                                }
                            )
                        template = {"sections": [{"name": "S", "fields": fields}]}
                        hypervisor = {} if minimal else _HYPERVISOR
                        args = (template, hypervisor, secret, "request-1", "res-1", "user-1")
                        case = (t_spell, field_type, second, minimal, secret is not None)
                        yield case, args, template


def _check(case, new_ctx, new_keys, main_ctx, main_keys, bare) -> list[str]:
    """What the matrix asserts for one input; an empty list when every rule holds."""
    problems = []
    if list(dict(new_ctx).items()) != list(main_ctx.items()):
        problems.append(f"{case}: the builder's context changed")
    new_env = context_to_env_vars(new_ctx, exclude=new_keys)
    main_env = _main_context_to_env_vars(main_ctx, exclude=main_keys)
    new_stored = redact_context_for_logging(new_ctx, new_keys)
    main_stored = _main_redact_context_for_logging(main_ctx, main_keys)
    # Every field value and every secret value: a superset of the password-typed ones.
    guarded = {_FIRST_VALUE, _SECOND_VALUE, _SECRET_VALUE}
    for channel, new, main in (
        ("environment", new_env.values(), main_env.values()),
        ("stored input", new_stored.values(), main_stored.values()),
    ):
        added = (guarded & set(new)) - set(main)
        if added:
            problems.append(f"{case}: {channel} carries {sorted(added)}, main did not")
    # The builder reports exactly its own keys (what it writes with no field, secret
    # entries excepted), each holding its own value whatever the fields hold.
    bare, bare_secret_keys = bare
    expected_written = set(bare) - bare_secret_keys
    if new_ctx.written != expected_written:
        problems.append(f"{case}: reports {sorted(new_ctx.written)}, wrote {expected_written}")
    for key in new_ctx.written:
        if new_ctx[key] != bare[key]:
            problems.append(f"{case}: {key} holds a field's value")
        if new_env.get(key.upper()) != context_to_env_vars({key: new_ctx[key]})[key.upper()]:
            problems.append(f"{case}: the environment lacks the builder's {key}")
        if new_stored[key] != new_ctx[key]:
            problems.append(f"{case}: the stored input masks the builder's {key}")
    return problems


@pytest.mark.parametrize("name", _CANDIDATE_NAMES)
def test_the_device_builders_exclusion_only_adds_protection_to_main(name):
    """For every spelling of a template field against its stored key, both types, a
    second field colliding in case, and the builder's optional inputs given or not:
    no field or secret value is in the environment or unmasked in the stored input
    unless main had it there too, and every value the builder wrote is in both."""
    problems = []
    for case, args, template in _device_cases(name):
        new_ctx = build_context(*args)
        main_ctx = _main_build_context(*args)
        bare = (build_context({**args[0], "field_data": {}}, *args[1:]), set())
        problems += _check(
            case,
            new_ctx,
            extract_password_keys(template, new_ctx),
            main_ctx,
            _main_extract_password_keys(template),
            bare,
        )
    assert problems == [], problems[:10]


@pytest.mark.parametrize("name", _CANDIDATE_NAMES)
def test_the_recipe_builders_exclusion_only_adds_protection_to_main(name):
    """The recipe's version of the matrix, with and without the secret key."""
    problems = []
    for case, args, template in _recipe_cases(name):
        new_ctx, new_secret = _build_recipe_context(*args)
        main_ctx, main_secret = _main_build_recipe_context(*args)
        bare = _build_recipe_context({"sections": []}, *args[1:])
        problems += _check(
            case,
            new_ctx,
            extract_password_keys(template, new_ctx) | new_secret,
            main_ctx,
            _main_extract_password_keys(template) | main_secret,
            bare,
        )
    assert problems == [], problems[:10]


# --- before and after, odder inputs: letters whose case mapping is not one to one,
# values that are None, empty, or a list, three spellings at once, a stored key with
# no template field. Held against the same reference implementations, compared per
# environment variable and per stored entry, so a value of any type is followed.
#
# `upper()` maps dotless i (U+0131) and long s (U+017F) to plain I and S, and sharp s
# (U+00DF) to SS, so `pa\u017f\u017fword`, `pa\u00dfword`, and `dev\u0131ce_\u0131d`
# match `password` and `device_id` in the environment; the Kelvin sign (U+212A) stays
# itself, so `to\u212aen` matches nothing.

_ODD_SPELLINGS = {
    "exact": str.lower,
    "upper": str.upper,
    "mixed": _mixed_case,
    "dotless-long-s": lambda name: name.replace("s", "\u017f").replace("i", "\u0131"),
    "sharp-s": lambda name: name.replace("ss", "\u00df"),
    "kelvin": lambda name: name.replace("k", "\u212a"),
}
_ODD_VALUES = {
    "text": lambda n: f"odd-value-{n}",
    "none": lambda n: None,
    "empty": lambda n: "",
    "list": lambda n: [f"odd-value-{n}"],
}
_ODD_SECRETS = (
    None,
    {_SECRET_KEY: "odd-secret"},
    {"to\u212aen": "odd-secret"},
    {"pa\u017f\u017fword": "odd-secret", "pa\u00dfword": "odd-secret-2"},
)


def _odd_spellings(name: str) -> list[str]:
    """Each distinct spelling of `name`, in `_ODD_SPELLINGS` order."""
    return list(dict.fromkeys(spell(name) for spell in _ODD_SPELLINGS.values()))


def _three_spellings(name: str) -> list[str]:
    """The exact, the upper-case, and the last odd spelling of `name`."""
    spellings = _odd_spellings(name)
    return [spellings[0], spellings[1], spellings[-1]]


def _odd_field_sets(name: str):
    """Template fields as (key, type) lists: none, one of each spelling and type, an
    unrelated password field, and three spellings at once in two type patterns."""
    spellings = _odd_spellings(name)
    yield []
    yield [("unrelated_field", "password")]
    for key in spellings:
        for field_type in _TYPES:
            yield [(key, field_type)]
    for pattern in (("password", "string", "password"), ("string", "password", "string")):
        yield list(zip(_three_spellings(name), pattern, strict=True))


def _odd_stored_keys(name: str):
    """The stored keys: one of each spelling, and three at once in two orders."""
    spellings = _odd_spellings(name)
    for key in spellings:
        yield [key]
    yield _three_spellings(name)
    yield _three_spellings(name)[::-1]


def _odd_device_cases(name: str):
    for fields in _odd_field_sets(name):
        for stored in _odd_stored_keys(name):
            for kind, value in _ODD_VALUES.items():
                for minimal in (False, True):
                    field_data = {key: value(i) for i, key in enumerate(stored)}
                    device = (
                        {"field_data": field_data}
                        if minimal
                        else {**_DEVICE, "field_data": field_data}
                    )
                    template = {
                        "sections": [{"fields": [{"key": k, "type": t} for k, t in fields]}]
                    }
                    args = (device, _DEVICE_ID, _USER_ID, None if minimal else _RESERVATION_ID)
                    yield (fields, stored, kind, minimal), args, template


def _odd_recipe_cases(name: str):
    for fields in _odd_field_sets(name):
        for kind, value in _ODD_VALUES.items():
            for secret in _ODD_SECRETS:
                for minimal in (False, True):
                    template = {
                        "sections": [
                            {
                                "fields": [
                                    {"key": k, "type": t, "default": value(i)}
                                    for i, (k, t) in enumerate(fields)
                                ]
                            }
                        ]
                    }
                    secret_data = (
                        None if secret is None else {k: value(v) for k, v in secret.items()}
                    )
                    hypervisor = {} if minimal else _HYPERVISOR
                    args = (template, hypervisor, secret_data, "request-1", "res-1", "user-1")
                    yield (fields, kind, secret, minimal), args, template


def _typed_text_entries(template: dict, ctx: dict, main_stored: dict) -> set[tuple[str, str]]:
    """(variable, value) for each field entry the template defines as a `string` field
    that main stored unmasked: an ordinary value. Where main's environment carried that
    variable with another entry's value (the entry that came last, a stored key the
    template does not define), the variable now holds the field's own value."""
    text_keys = {
        f"HERD_{field['key']}"
        for section in template.get("sections", [])
        for field in section.get("fields", [])
        if field.get("type") == "string"
    }
    pairs = set()
    for key in text_keys & set(ctx) - set(getattr(ctx, "written", ())):
        if main_stored.get(key) != _MASK:
            pairs.update(context_to_env_vars({key: ctx[key]}).items())
    return pairs


def _check_by_variable(
    case, new_ctx, new_keys, main_ctx, main_keys, bare, template=None
) -> list[str]:
    """Every variable of the environment holds what main's held, the builder's own
    value, or, for a variable main carried, the value of a `string` field main stored
    unmasked; every entry main
    masked is still masked unless the builder wrote it; every builder-written value is
    carried and stored unmasked."""
    problems = []
    if list(dict(new_ctx).items()) != list(main_ctx.items()):
        problems.append(f"{case}: the builder's context changed")
    new_env = context_to_env_vars(new_ctx, exclude=new_keys)
    main_env = _main_context_to_env_vars(main_ctx, exclude=main_keys)
    new_stored = redact_context_for_logging(new_ctx, new_keys)
    main_stored = _main_redact_context_for_logging(main_ctx, main_keys)
    bare, bare_secret_keys = bare
    if new_ctx.written != set(bare) - bare_secret_keys:
        problems.append(f"{case}: reports {sorted(new_ctx.written)}")
    builder_env = context_to_env_vars({key: new_ctx[key] for key in new_ctx.written})
    typed_text = _typed_text_entries(template or {}, new_ctx, main_stored)
    for variable, value in new_env.items():
        if variable in builder_env and builder_env[variable] == value:
            continue
        if (variable, value) in typed_text and variable in main_env:
            continue
        if variable not in main_env or main_env[variable] != value:
            problems.append(f"{case}: {variable} holds what main did not carry")
    for key, value in main_stored.items():
        if value == _MASK and key not in new_ctx.written and new_stored[key] != _MASK:
            problems.append(f"{case}: {key} is unmasked, main masked it")
    for key in new_ctx.written:
        if new_ctx[key] != bare[key]:
            problems.append(f"{case}: {key} holds a field's value")
        if new_env.get(key.upper()) != builder_env[key.upper()]:
            problems.append(f"{case}: the environment lacks the builder's {key}")
        if new_stored[key] != new_ctx[key]:
            problems.append(f"{case}: the stored input masks the builder's {key}")
    return problems


def test_the_odd_spellings_are_the_ones_described():
    assert "pa\u017f\u017fword".upper() == "pa\u00dfword".upper() == "PASSWORD"
    assert "dev\u0131ce_\u0131d".upper() == "DEVICE_ID"
    assert "to\u212aen".upper() != "TOKEN"
    assert _odd_spellings("password")[3:] == ["pa\u017f\u017fword", "pa\u00dfword"]
    assert len(_odd_spellings("secret_token")) == 5


@pytest.mark.parametrize("name", _CANDIDATE_NAMES)
def test_the_device_builders_exclusion_only_adds_protection_to_main_for_odd_inputs(name):
    """Stored keys spelled with letters whose case mapping is not one to one, values
    that are None, empty, or a list, three spellings at once, and stored keys with no
    template field: the environment and the stored input carry nothing main kept out."""
    problems = []
    count = 0
    for case, args, template in _odd_device_cases(name):
        count += 1
        bare = (build_context({**args[0], "field_data": {}}, *args[1:]), set())
        new_ctx = build_context(*args)
        problems += _check_by_variable(
            case,
            new_ctx,
            extract_password_keys(template, new_ctx),
            _main_build_context(*args),
            _main_extract_password_keys(template),
            bare,
            template,
        )
    assert count > 300
    assert problems == [], problems[:10]


@pytest.mark.parametrize("name", _CANDIDATE_NAMES)
def test_the_recipe_builders_exclusion_only_adds_protection_to_main_for_odd_inputs(name):
    """The recipe's version, with secret keys spelled the same odd ways."""
    problems = []
    count = 0
    for case, args, template in _odd_recipe_cases(name):
        count += 1
        new_ctx, new_secret = _build_recipe_context(*args)
        main_ctx, main_secret = _main_build_recipe_context(*args)
        problems += _check_by_variable(
            case,
            new_ctx,
            extract_password_keys(template, new_ctx) | new_secret,
            main_ctx,
            _main_extract_password_keys(template) | main_secret,
            _build_recipe_context({"sections": []}, *args[1:]),
        )
    assert count > 300
    assert problems == [], problems[:10]


# --- parity: the reserved list is exactly what the code writes -------------------

_APP_DIR = Path(execution_service_module.__file__).resolve().parents[1]
_DEVICE_BUILDER = ("services/execution_service.py", "build_context")
_RECIPE_BUILDER = ("services/nats_consumer.py", "_build_recipe_context")
_SANDBOX_ENV = ("services/driver_sandbox.py", "execute_driver_method")
# Package validation's stand-in recipe context: no template field is in it.
_NO_FIELDS = ("services/package_validator.py", "_synthetic_context")
_WRITERS = {_DEVICE_BUILDER, _RECIPE_BUILDER, _SANDBOX_ENV, _NO_FIELDS}

# The ONE way to exempt a dict that holds a `HERD_` key but is not a driver's context
# (a log record's fields, a table of setting names): (module under app/, innermost
# function or "<module>") to the reason no driver ever receives it. Empty today.
NOT_A_DRIVER_CONTEXT: dict[tuple[str, str], str] = {}


def _key_text(node, names: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _key_text(node.left, names), _key_text(node.right, names)
        if left is None and right is None:
            return None
        return (left if left is not None else "{}") + (right if right is not None else "{}")
    return None


def _string_names(nodes) -> dict[str, str]:
    """Names bound by `name = <text>` or `name: <type> = <text>` among `nodes`."""
    names: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        text = _key_text(value, names)
        if isinstance(target, ast.Name) and text is not None:
            names[target.id] = text
    return names


def _scan(tree: ast.AST) -> dict[str, list[tuple[str, int]]]:
    """Innermost function (or "<module>") to the HERD_ keys it writes into a dict."""
    module_names = _string_names(tree.body)
    owner: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for child in ast.walk(node):
                owner[child] = node
    local_names: dict[ast.AST, dict[str, str]] = {}
    writes: dict[str, list[tuple[str, int]]] = {}
    for node in ast.walk(tree):
        keys = []
        if isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            keys += [t.slice for t in targets if isinstance(t, ast.Subscript)]
        elif isinstance(node, ast.Dict):
            keys += [k for k in node.keys if k is not None]
        elif isinstance(node, ast.DictComp):
            keys.append(node.key)
        elif isinstance(node, ast.Call):
            keys += [ast.Constant(kw.arg) for kw in node.keywords if kw.arg]
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "setdefault" and node.args:
                keys.append(node.args[0])
        if not keys:
            continue
        function = owner.get(node)
        names = dict(module_names)
        if function is not None:
            if function not in local_names:
                local_names[function] = _string_names(ast.walk(function))
            names |= local_names[function]
        where = function.name if function is not None else "<module>"
        for key in keys:
            text = _key_text(key, names)
            if text is not None and text.startswith("HERD_"):
                writes.setdefault(where, []).append((text, node.lineno))
    return writes


def _herd_key_writes() -> dict[tuple[str, str], list[tuple[str, int]]]:
    """(module, innermost function) to the HERD_ keys it writes into a dict."""
    writes: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for path in sorted(_APP_DIR.rglob("*.py")):
        module = path.relative_to(_APP_DIR).as_posix()
        for function, found in _scan(ast.parse(path.read_text())).items():
            writes[(module, function)] = found
    return writes


_WRITES = _herd_key_writes()


def _written(where: tuple[str, str]) -> set[str]:
    return {text for text, _ in _WRITES.get(where, [])}


def _constant_names(where: tuple[str, str]) -> set[str]:
    return {text for text in _written(where) if "{}" not in text}


def test_no_herd_key_is_written_into_a_dict_outside_the_context_builders():
    """A key added after a builder returns (in a caller, on the way to the sandbox)
    would reach the driver without being reserved: write it in the builder instead."""
    outside = sorted(
        f"{module}:{line} ({function}) writes {text}"
        for (module, function), found in _WRITES.items()
        if (module, function) not in _WRITERS | NOT_A_DRIVER_CONTEXT.keys()
        for text, line in found
    )
    assert outside == [], (
        "a driver's context: move each write into build_context or _build_recipe_context "
        "and reserve its name; a dict that is not a driver's context (no driver ever "
        "receives it): add its (module, function) to NOT_A_DRIVER_CONTEXT in this file "
        f"with the reason: {outside}"
    )
    assert _written(_DEVICE_BUILDER) and _written(_RECIPE_BUILDER) and _written(_SANDBOX_ENV)


def test_every_exempt_dict_still_writes_a_herd_key():
    """A row of NOT_A_DRIVER_CONTEXT whose place no longer writes one is removed."""
    stale = sorted(where for where in NOT_A_DRIVER_CONTEXT if not _written(where))
    assert stale == [], f"remove from NOT_A_DRIVER_CONTEXT: {stale}"
    assert not NOT_A_DRIVER_CONTEXT.keys() & _WRITERS


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('def f(c):\n    c["HERD_extra"] = 1\n', "HERD_extra"),
        ('def f(c):\n    c.update({"HERD_extra": 1})\n', "HERD_extra"),
        ("def f(c):\n    c.update(HERD_extra=1)\n", "HERD_extra"),
        ('def f(c):\n    c.setdefault("HERD_extra", 1)\n', "HERD_extra"),
        ('def f(c, k):\n    c[f"HERD_{k}"] = 1\n', "HERD_{}"),
        ('def f(c):\n    c["HERD_" + "extra"] = 1\n', "HERD_extra"),
        ('def f(c, k):\n    c["HERD_" + k] = 1\n', "HERD_{}"),
        ('_P = "HERD_"\ndef f(c):\n    c[_P + "extra"] = 1\n', "HERD_extra"),
        ('_EXTRA_KEY: str = "HERD_extra"\ndef f(c):\n    c[_EXTRA_KEY] = 1\n', "HERD_extra"),
        ('def f(c):\n    key: str = "HERD_extra"\n    c[key] = 1\n', "HERD_extra"),
        ('def f(c, d):\n    c.update({"HERD_" + k: v for k, v in d.items()})\n', "HERD_{}"),
        ('def f(c, d):\n    c.update({"HERD_extra": v for v in d})\n', "HERD_extra"),
    ],
    ids=[
        "subscript",
        "dict-literal",
        "keyword",
        "setdefault",
        "f-string",
        "concatenation",
        "concatenation-with-data",
        "concatenation-of-a-name",
        "annotated-module-constant",
        "annotated-local",
        "comprehension-of-concatenation",
        "comprehension",
    ],
)
def test_the_scan_resolves_each_documented_form(source, expected):
    assert expected in {text for text, _ in _scan(ast.parse(source)).get("f", [])}


def test_a_module_level_dict_is_scanned_too():
    assert _scan(ast.parse('_LOG_FIELDS = {"HERD_FAULT_INJECTION": "x"}\n')) == {
        "<module>": [("HERD_FAULT_INJECTION", 1)]
    }


@pytest.mark.parametrize(
    "source",
    [
        'def f(c):\n    c["HERD_%s" % "extra"] = 1\n',
        'def f(c):\n    c["HERD_{}".format("extra")] = 1\n',
        "def f(c, d):\n    c.update(d)\n",
    ],
    ids=["percent", "format", "merged-dict"],
)
def test_the_scan_limits_are_the_documented_ones(source):
    """The module docstring lists these as not seen; a scan that learns one updates it."""
    assert _scan(ast.parse(source)) == {}


def test_the_builders_write_only_the_field_keys_and_the_secret_entries_as_templates():
    """The only computed keys: each field as HERD_<key>, and each secret key."""
    templated = {t for t in _written(_DEVICE_BUILDER) | _written(_RECIPE_BUILDER) if "{}" in t}
    assert templated == {"HERD_{}", f"HERD_{RESERVED_DYNAMIC_FIELD_KEY_PREFIX}{{}}"}
    assert {t for t in _written(_DEVICE_BUILDER) if "{}" in t} == {"HERD_{}"}


def test_the_reserved_list_is_exactly_the_names_the_code_writes():
    written = {
        text.removeprefix("HERD_").lower()
        for where in (_DEVICE_BUILDER, _RECIPE_BUILDER, _SANDBOX_ENV)
        for text in _constant_names(where)
    }
    not_reserved = sorted(written - RESERVED_FIELD_KEYS)
    written_nowhere = sorted(RESERVED_FIELD_KEYS - written)
    assert not_reserved == [], (
        "written into a driver's context or the child's environment but not reserved: "
        f"add to RESERVED_FIELD_KEYS in herd_common/driver_context.py: {not_reserved}"
    )
    assert written_nowhere == [], (
        "reserved but written nowhere: remove from RESERVED_FIELD_KEYS in "
        f"herd_common/driver_context.py (and the documents that list it): {written_nowhere}"
    )


def test_real_calls_agree_with_the_scan(tmp_path, monkeypatch):
    """A builder that wrote a key the scan cannot resolve fails here, and so does one
    that reports other keys than the ones it wrote."""
    device = _device_context({})
    assert {f"HERD_{n}" for n in DEVICE_METADATA_NAMES} == _constant_names(_DEVICE_BUILDER)
    assert device.written == _constant_names(_DEVICE_BUILDER)
    recipe, secret_keys = _recipe_context([])
    assert set(recipe) == _constant_names(_RECIPE_BUILDER) | {f"HERD_secret_{_SECRET_KEY}"}
    assert recipe.written == _constant_names(_RECIPE_BUILDER)
    assert secret_keys == {f"HERD_secret_{_SECRET_KEY}"}
    sandbox = {f"HERD_{n}" for n in _sandbox_variable_names(tmp_path, monkeypatch)}
    assert sandbox == _constant_names(_SANDBOX_ENV)
