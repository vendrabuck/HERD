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
  secret key: the field's value reaches the context file under its own spelling;
- the child's environment variable of a name the builder writes, or of a sandbox
  variable, in any spelling, holds the builder's or the sandbox's value, also when the
  field is password-typed (a secret entry is never in the environment).

The parity tests read the names from the code. An AST scan of `app/` lists every
`HERD_` key written into a dict (an assignment to a subscript, a dict literal key, a
keyword argument, `setdefault`), resolving module-level and function-local string
names and f-strings, and fails when one is written outside `build_context`,
`_build_recipe_context`, the sandbox's own environment in `execute_driver_method`, or
package validation's stand-in context (which holds no template field). So a key a
caller adds after a builder returns fails, and so does a key a builder writes only on
some inputs. `RESERVED_FIELD_KEYS` must then EQUAL the names the builders and the
sandbox write (the per-secret entries are the dynamic-only prefix instead), and the
builders' `DEVICE_CONTEXT_KEYS` and `RECIPE_CONTEXT_KEYS` must equal what each writes;
real calls and a real child spawn must agree with the scan.

Limits: a key the scan cannot resolve to text (computed from data at run time, or
merged in from a dict built outside `app/`) is not seen. A key without the `HERD_`
prefix is out of scope: no field can produce one, since every field arrives prefixed;
the sandbox's `dry_run` is the one such key.
"""

import ast
import uuid
from pathlib import Path

import pytest
from app.services import driver_sandbox
from app.services import execution_service as execution_service_module
from app.services.driver_sandbox import context_to_env_vars, execute_driver_method
from app.services.execution_service import (
    DEVICE_CONTEXT_KEYS,
    build_context,
    extract_password_keys,
    redact_context_for_logging,
)
from app.services.nats_consumer import RECIPE_CONTEXT_KEYS, _build_recipe_context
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


def _device_context(field_data: dict) -> dict:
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


def test_another_spelling_of_a_secret_entry_reaches_the_environment_with_its_own_value():
    """`SECRET_TOKEN` is not the secret entry: its own value is carried, the secret is not."""
    fields = [{"key": "SECRET_TOKEN", "type": "string", "default": _FIELD_VALUE}]
    context, secret_keys = _recipe_context(fields)
    password_keys = (
        extract_password_keys({"sections": [{"fields": fields}]}, written_over=RECIPE_CONTEXT_KEYS)
        | secret_keys
    )
    env = context_to_env_vars(context, exclude=password_keys)
    assert env["HERD_SECRET_TOKEN"] == _FIELD_VALUE
    assert _SECRET_VALUE not in env.values()


def test_a_reserved_name_the_builder_does_not_write_collides_with_nothing():
    """`request_id` is written only into a recipe's context: on a device the field's
    value reaches the context and the environment."""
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
    password_keys = extract_password_keys(
        _password_template(field_key), written_over=DEVICE_CONTEXT_KEYS
    )
    env, output = _spawn(tmp_path, monkeypatch, context, password_keys)
    expected = context_to_env_vars({f"HERD_{name}": metadata[f"HERD_{name}"]})
    assert env[f"HERD_{name.upper()}"] == expected[f"HERD_{name.upper()}"]
    assert _FIELD_VALUE not in env.values()
    if field_key != name:
        assert output["context"][f"HERD_{field_key}"] == _FIELD_VALUE
        assert redact_context_for_logging(context, password_keys)[f"HERD_{field_key}"] == (
            "***REDACTED***"
        )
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
    password_keys = (
        extract_password_keys(_password_template(field_key), written_over=RECIPE_CONTEXT_KEYS)
        | secret_keys
    )
    env, _ = _spawn(tmp_path, monkeypatch, context, password_keys)
    assert env[name.upper()] == context_to_env_vars({name: context[name]})[name.upper()]
    assert _FIELD_VALUE not in env.values()
    assert redact_context_for_logging(context, password_keys)[name] == context[name]


def test_a_password_field_the_builder_does_not_write_stays_out_of_the_child(tmp_path, monkeypatch):
    """A device's `request_id` is not device metadata: its value is the field's, a
    credential, and stays redacted and out of the environment."""
    context = _device_context({"request_id": _FIELD_VALUE})
    password_keys = extract_password_keys(
        _password_template("request_id"), written_over=DEVICE_CONTEXT_KEYS
    )
    assert password_keys == {"HERD_request_id"}
    env, output = _spawn(tmp_path, monkeypatch, context, password_keys)
    assert "HERD_REQUEST_ID" not in env
    assert output["context"]["HERD_request_id"] == _FIELD_VALUE


# --- parity: the reserved list is exactly what the code writes -------------------

_APP_DIR = Path(execution_service_module.__file__).resolve().parents[1]
_DEVICE_BUILDER = ("services/execution_service.py", "build_context")
_RECIPE_BUILDER = ("services/nats_consumer.py", "_build_recipe_context")
_SANDBOX_ENV = ("services/driver_sandbox.py", "execute_driver_method")
# Package validation's stand-in recipe context: no template field is in it.
_NO_FIELDS = ("services/package_validator.py", "_synthetic_context")
_WRITERS = {_DEVICE_BUILDER, _RECIPE_BUILDER, _SANDBOX_ENV, _NO_FIELDS}


def _key_text(node, names: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    return None


def _string_names(nodes) -> dict[str, str]:
    """Names bound by `name = <string, f-string, or such a name>` among `nodes`."""
    names: dict[str, str] = {}
    for node in nodes:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            text = _key_text(node.value, names)
            if isinstance(target, ast.Name) and text is not None:
                names[target.id] = text
    return names


def _herd_key_writes() -> dict[tuple[str, str], list[tuple[str, int]]]:
    """(module, innermost function) to the HERD_ keys it writes into a dict."""
    writes: dict[tuple[str, str], list[tuple[str, int]]] = {}
    for path in sorted(_APP_DIR.rglob("*.py")):
        module = path.relative_to(_APP_DIR).as_posix()
        tree = ast.parse(path.read_text())
        module_names = _string_names(tree.body)
        owner: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                for child in ast.walk(node):
                    owner[child] = node
        local_names: dict[ast.AST, dict[str, str]] = {}
        for node in ast.walk(tree):
            keys = []
            if isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                keys += [t.slice for t in targets if isinstance(t, ast.Subscript)]
            elif isinstance(node, ast.Dict):
                keys += [k for k in node.keys if k is not None]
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
            where = (module, function.name if function is not None else "<module>")
            for key in keys:
                text = _key_text(key, names)
                if text is not None and text.startswith("HERD_"):
                    writes.setdefault(where, []).append((text, node.lineno))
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
        if (module, function) not in _WRITERS
        for text, line in found
    )
    assert outside == [], (
        f"move each into build_context or _build_recipe_context (and reserve it): {outside}"
    )
    assert _written(_DEVICE_BUILDER) and _written(_RECIPE_BUILDER) and _written(_SANDBOX_ENV)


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


def test_each_builders_key_constant_is_exactly_what_it_writes():
    """extract_password_keys subtracts these; a key missing here would be dropped
    from the child's environment by a password field spelled like it."""
    assert set(DEVICE_CONTEXT_KEYS) == _constant_names(_DEVICE_BUILDER)
    assert set(RECIPE_CONTEXT_KEYS) == _constant_names(_RECIPE_BUILDER)


def test_real_calls_agree_with_the_scan(tmp_path, monkeypatch):
    """A builder that wrote a key the scan cannot resolve fails here."""
    assert {f"HERD_{n}" for n in DEVICE_METADATA_NAMES} == _constant_names(_DEVICE_BUILDER)
    recipe = {f"HERD_{n}" for n in RECIPE_METADATA_NAMES}
    assert recipe == _constant_names(_RECIPE_BUILDER) | {f"HERD_secret_{_SECRET_KEY}"}
    sandbox = {f"HERD_{n}" for n in _sandbox_variable_names(tmp_path, monkeypatch)}
    assert sandbox == _constant_names(_SANDBOX_ENV)
