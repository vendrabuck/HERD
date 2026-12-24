"""A stored key the template does not define, beside a field the template does define.

`extract_password_keys(template, context)` names the context entries the password
exclusion withholds from the driver child's environment and masks in a run's stored
input (CFG-EXEC-7, CFG-SBX-3). A field the template defines as a field that counts as
`password` is matched in any case (#1796); a stored key the template does not define
as a field is matched by its own key only (`driver_sandbox.PasswordKeys.exact`), so a
field of a known non-password type whose key differs from it only in case keeps its
value in the stored input and in its environment variable.

The matrix enumerates every pair of a template field (each known type, `password`, a
field with no type, and one with a type outside the known set) and a second stored key
(none, the field's key in another case, or an unrelated key), on a device template:

- a field of a known non-password type is stored unmasked and its environment variable
  holds its own value;
- a `password` field, and a field whose type is missing or unknown, is masked and its
  variable is absent, and so is every variable spelled like it in another case;
- the stored key the template does not define is masked, and its value is in no
  variable.

On a dynamic template a stored key the template does not define is a recipe's returned
instance attribute and is carried, unless it equals a password field's key in another
case (`docs/DRIVERS.md`, Credentials in returned field_data).
"""

import uuid

import pytest
from app.services.driver_sandbox import (
    PasswordKeys,
    context_to_env_vars,
    withheld_context_keys,
)
from app.services.execution_service import (
    build_context,
    extract_password_keys,
    redact_context_for_logging,
)
from app.services.nats_consumer import _build_recipe_context

MASK = "***REDACTED***"
UNTYPED_VALUE = "untyped-stored-value"
# A field type and a stored value of that type; None and "secret" are a field with no
# type and one with a type outside the known set: both count as `password`.
FIELD_TYPES = {
    "string": ("10.0.0.5", False),
    "number": (22, False),
    "boolean": (True, False),
    "dropdown": ("a", False),
    "password": ("field-secret", True),
    None: ("no-type-value", True),
    "secret": ("unknown-type-value", True),
}
# The second stored key, against the field's key `host`.
SECOND_KEYS = {"none": None, "in another case": "HOST", "mixed case": "Host", "unrelated": "old"}


def _template(field_type, template_type="device") -> dict:
    field = {"key": "host", "label": "Host"}
    if field_type is not None:
        field["type"] = field_type
    if field_type == "dropdown":
        field["options"] = ["a", "b"]
    return {"template_type": template_type, "sections": [{"name": "S", "fields": [field]}]}


def _run(field_type, second, template_type="device"):
    value, _ = FIELD_TYPES[field_type]
    field_data = {"host": value}
    if second is not None:
        field_data[second] = UNTYPED_VALUE
    context = build_context(
        {"name": "d", "field_data": field_data}, uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    )
    keys = extract_password_keys(_template(field_type, template_type), context)
    return (
        context,
        context_to_env_vars(context, exclude=keys),
        redact_context_for_logging(context, keys),
    )


@pytest.mark.parametrize("field_type", list(FIELD_TYPES))
@pytest.mark.parametrize("relation", list(SECOND_KEYS))
def test_a_typed_field_beside_a_stored_key_the_template_does_not_define(field_type, relation):
    value, password_like = FIELD_TYPES[field_type]
    second = SECOND_KEYS[relation]
    context, env, stored = _run(field_type, second)
    own_variable = context_to_env_vars({"HERD_host": value})["HERD_HOST"]
    if password_like:
        assert stored["HERD_host"] == MASK
        assert "HERD_HOST" not in env
        assert own_variable not in env.values()
    else:
        assert stored["HERD_host"] == value
        assert env["HERD_HOST"] == own_variable
    if second is not None:
        assert stored[f"HERD_{second}"] == MASK
        assert UNTYPED_VALUE not in env.values()
    # The builder's own entries are carried as written.
    for key in context.written:
        assert stored[key] == context[key]


def test_a_text_field_beside_its_key_upper_cased_keeps_its_variable():
    """Template field `host` (string), stored `{host, HOST}`: the variable `HERD_HOST`
    holds the text field's value, the stored input keeps it, and masks `HOST`."""
    context, env, stored = _run("string", "HOST")
    assert env["HERD_HOST"] == "10.0.0.5"
    assert stored["HERD_host"] == "10.0.0.5"
    assert stored["HERD_HOST"] == MASK
    keys = extract_password_keys(_template("string"), context)
    assert set(keys) == {"HERD_HOST"} and keys.exact == {"HERD_HOST"}


@pytest.mark.parametrize("field_type", list(FIELD_TYPES))
@pytest.mark.parametrize("relation", list(SECOND_KEYS))
def test_on_a_dynamic_template_only_a_password_fields_other_spelling_is_withheld(
    field_type, relation
):
    """The same pairs on a dynamic template: a stored key the template does not define is
    a recipe's attribute and is stored unmasked, unless it spells a field that counts as
    `password` in another case."""
    value, password_like = FIELD_TYPES[field_type]
    second = SECOND_KEYS[relation]
    _, env, stored = _run(field_type, second, "dynamic")
    assert stored["HERD_host"] == (MASK if password_like else value)
    if second is None:
        return
    spells_the_field = second.upper() == "HOST"
    if password_like and spells_the_field:
        assert stored[f"HERD_{second}"] == MASK
        assert UNTYPED_VALUE not in env.values()
    else:
        assert stored[f"HERD_{second}"] == UNTYPED_VALUE
    if not spells_the_field:
        assert env[f"HERD_{second.upper()}"] == UNTYPED_VALUE


def test_a_password_field_still_withholds_every_spelling_of_its_key():
    """#1796 as it was: a `password` field's key is matched in any case, also against a
    field the template defines as text under another spelling."""
    template = {
        "sections": [
            {
                "fields": [
                    {"key": "password", "type": "password"},
                    {"key": "PASSWORD", "type": "string"},
                ]
            }
        ]
    }
    context = build_context(
        {"field_data": {"password": "p1", "PASSWORD": "p2", "Password": "p3"}},
        uuid.uuid4(),
        uuid.uuid4(),
    )
    keys = extract_password_keys(template, context)
    assert keys.any_case() == {"HERD_password"}
    assert withheld_context_keys(context, keys) == {
        "HERD_password",
        "HERD_PASSWORD",
        "HERD_Password",
    }


# A spelling of a password field's key that one fold joins to it and the other keeps
# apart: `str.upper` joins a dotless i (U+0131) to `i`, `str.casefold` joins the Kelvin
# sign (U+212A) to `k`. `herd_common.field_masking.any_case_match` matches under either.
OTHER_SPELLINGS = {
    "dotless i, joined by upper": ("pin", "p\u0131n"),
    "Kelvin sign, joined by casefold": ("key", "\u212aey"),
}


@pytest.mark.parametrize("case", list(OTHER_SPELLINGS))
def test_a_recipe_attribute_either_fold_joins_to_a_password_key_is_withheld(case):
    """On a dynamic template a stored key the template does not define is withheld and
    masked when it is a password field's key in another case under `str.upper` or
    `str.casefold`, as inventory masks it and the assistant's tools drop it."""
    field, spelling = OTHER_SPELLINGS[case]
    template = {
        "template_type": "dynamic",
        "sections": [{"fields": [{"key": field, "type": "password"}]}],
    }
    context = build_context(
        {"field_data": {field: "1234", spelling: "5678", "mgmt": "10.0.0.9"}},
        uuid.uuid4(),
        uuid.uuid4(),
    )
    keys = extract_password_keys(template, context)
    stored = redact_context_for_logging(context, keys)
    env = context_to_env_vars(context, exclude=keys)
    assert (stored[f"HERD_{field}"], stored[f"HERD_{spelling}"], stored["HERD_mgmt"]) == (
        MASK,
        MASK,
        "10.0.0.9",
    )
    assert {"1234", "5678"}.isdisjoint(env.values())
    assert env["HERD_MGMT"] == "10.0.0.9"


@pytest.mark.parametrize("case", list(OTHER_SPELLINGS))
def test_a_password_fields_key_matches_a_typed_field_either_fold_joins_to_it(case):
    """A `password` field's key is matched in any case (#1796) under either fold, a
    field the template types as text under that other spelling included."""
    field, spelling = OTHER_SPELLINGS[case]
    template = {
        "sections": [
            {"fields": [{"key": field, "type": "password"}, {"key": spelling, "type": "string"}]}
        ]
    }
    context = build_context(
        {"field_data": {field: "p1", spelling: "p2"}}, uuid.uuid4(), uuid.uuid4()
    )
    keys = extract_password_keys(template, context)
    assert withheld_context_keys(context, keys) == {f"HERD_{field}", f"HERD_{spelling}"}


def test_a_field_with_no_type_withholds_a_typed_field_spelled_like_it_in_another_case():
    """A field whose type is missing counts as `password`, so its key withholds every
    entry whose key matches it in any case: template `host` (no type) beside `HOST`
    (`string`), stored `{host, HOST}`, withholds and masks both."""
    template = {
        "template_type": "device",
        "sections": [{"fields": [{"key": "host"}, {"key": "HOST", "type": "string"}]}],
    }
    context = build_context(
        {"field_data": {"host": "no-type-value", "HOST": "10.0.0.5"}},
        uuid.uuid4(),
        uuid.uuid4(),
    )
    keys = extract_password_keys(template, context)
    assert keys.any_case() == {"HERD_host"}
    assert withheld_context_keys(context, keys) == {"HERD_host", "HERD_HOST"}
    env = context_to_env_vars(context, exclude=keys)
    stored = redact_context_for_logging(context, keys)
    assert (stored["HERD_host"], stored["HERD_HOST"]) == (MASK, MASK)
    assert "HERD_HOST" not in env
    assert {"no-type-value", "10.0.0.5"}.isdisjoint(env.values())


# --- PasswordKeys: what each set operation keeps ------------------------------------

# Three spellings of one variable: a typed field's entry, and two the template does not
# define.
SPELLINGS = {"HERD_host": "typed", "HERD_HOST": "untyped", "HERD_Host": "u2"}


def test_password_keys_keeps_exact_through_a_union_with_it_on_the_left_or_a_frozenset():
    keys = PasswordKeys({"HERD_pw"}, {"HERD_HOST"})
    for union in (keys | {"HERD_secret_x"}, frozenset({"HERD_secret_x"}) | keys, keys | set()):
        assert isinstance(union, PasswordKeys)
        assert union.exact == {"HERD_HOST"}
    assert (keys | {"HERD_secret_x"}).any_case() == {"HERD_pw", "HERD_secret_x"}
    assert set(keys) == {"HERD_pw", "HERD_HOST"}


def test_a_union_assignment_rebinds_to_a_union_that_matches_the_added_keys_in_any_case():
    """`keys |= other` rebinds through `PasswordKeys.__or__`: an added key given exact
    before is matched in any case after, so every spelling of it is withheld."""
    keys = original = PasswordKeys({"HERD_pw"}, {"HERD_HOST"})
    assert withheld_context_keys(SPELLINGS, keys) == {"HERD_HOST"}
    keys |= {"HERD_HOST"}
    assert keys is not original and original.exact == {"HERD_HOST"}
    assert isinstance(keys, PasswordKeys) and keys.exact == frozenset()
    assert withheld_context_keys(SPELLINGS, keys) == set(SPELLINGS)
    assert withheld_context_keys(SPELLINGS, keys) == withheld_context_keys(
        SPELLINGS, original | {"HERD_HOST"}
    )


def test_password_keys_has_no_method_that_changes_it_in_place():
    keys = PasswordKeys({"HERD_pw"}, {"HERD_HOST"})
    for method in (
        "add",
        "update",
        "discard",
        "remove",
        "pop",
        "clear",
        "difference_update",
        "intersection_update",
        "symmetric_difference_update",
        "__ior__",
        "__iand__",
        "__isub__",
        "__ixor__",
    ):
        assert not hasattr(keys, method), method
    assert isinstance(keys, frozenset)


def test_a_key_given_both_ways_is_matched_in_any_case():
    keys = PasswordKeys({"HERD_pw"}, {"HERD_pw", "HERD_old"})
    assert keys.exact == {"HERD_old"}
    joined = PasswordKeys((), {"HERD_old"}) | {"HERD_old"}
    assert joined.exact == frozenset()
    context = {"HERD_old": "v", "HERD_Old": "w"}
    assert withheld_context_keys(context, PasswordKeys((), {"HERD_old"})) == {"HERD_old"}
    assert withheld_context_keys(context, joined) == {"HERD_old", "HERD_Old"}


def test_any_other_set_operation_matches_every_member_in_any_case():
    """A plain set or frozenset made from it, a plain set on the left of `|` included,
    withholds more, never less."""
    keys = PasswordKeys((), {"HERD_HOST"})
    assert withheld_context_keys(SPELLINGS, keys) == {"HERD_HOST"}
    for plain in (
        set(keys),
        keys.copy(),
        keys & {"HERD_HOST"},
        keys - set(),
        {"HERD_x"} | keys,
        keys.union({"HERD_x"}),
    ):
        assert not isinstance(plain, PasswordKeys)
        assert withheld_context_keys(SPELLINGS, plain) == set(SPELLINGS)


# Stored `sections` that do not name the template's fields (INV-TPL-34), as inventory's
# internal template read may answer them, or a body without the key.
UNNAMED_SECTIONS = {
    "missing": {},
    "null": {"sections": None},
    "empty": {"sections": []},
    "no fields": {"sections": [{"name": "S"}]},
    "field without a key": {"sections": [{"name": "S", "fields": [{"type": "string"}]}]},
    "a good section beside a bad one": {
        "sections": [{"name": "S", "fields": [{"key": "host", "type": "string"}]}, {"name": "T"}]
    },
}


@pytest.mark.parametrize("template_type", ["device", "dynamic", "port", None])
@pytest.mark.parametrize("shape", list(UNNAMED_SECTIONS))
def test_every_field_entry_is_withheld_when_the_template_does_not_name_its_fields(
    shape, template_type
):
    """On every template type each field entry is masked in the stored input and absent
    from the child's environment, while the driver's own context keeps every value and
    the builder's entries are carried."""
    field_data = {"host": "stored-host", "admin_password": "stored-pw", "mgmt": "stored-mgmt"}
    context = build_context({"name": "d", "field_data": field_data}, uuid.uuid4(), uuid.uuid4())
    before = dict(context)
    template = {"template_type": template_type, **UNNAMED_SECTIONS[shape]}
    keys = extract_password_keys(template, context)
    assert keys == {"HERD_host", "HERD_admin_password", "HERD_mgmt"}
    stored = redact_context_for_logging(context, keys)
    env = context_to_env_vars(context, exclude=keys)
    for key in field_data:
        assert stored[f"HERD_{key}"] == MASK
        assert f"HERD_{key.upper()}" not in env
    assert not any("stored-" in value for value in env.values())
    for key in context.written:
        assert stored[key] == context[key]
        assert key.upper() in env
    assert dict(context) == before
    assert {k: context[f"HERD_{k}"] for k in field_data} == field_data


def test_a_dynamic_template_with_no_password_field_withholds_no_entry():
    """The other direction: a template that names its fields, none of them a password."""
    context = build_context(
        {"name": "d", "field_data": {"host": "h", "mgmt": "m"}}, uuid.uuid4(), uuid.uuid4()
    )
    template = {
        "template_type": "dynamic",
        "sections": [{"name": "S", "fields": [{"key": "host", "type": "string"}]}],
    }
    assert extract_password_keys(template, context) == set()


# Sections beside which `_build_recipe_context` reads one good field, `host`.
SKIPPED_SECTIONS = {
    "a section that is no object": "T",
    "a null section": None,
    "a section without fields": {"name": "T"},
    "fields null": {"name": "T", "fields": None},
    "fields an object": {"name": "T", "fields": {"key": "x"}},
    "a field that is no object": {"name": "T", "fields": ["x", None]},
    "a field without a key": {"name": "T", "fields": [{"default": "x"}]},
}


def _recipe_context(template: dict):
    return _build_recipe_context(template, {"endpoint": "https://hv.test"}, {}, "r", "s", "u")


@pytest.mark.parametrize("shape", list(SKIPPED_SECTIONS))
def test_a_recipes_context_skips_a_malformed_section_or_field_and_keeps_the_good_ones(shape):
    good = {"name": "S", "fields": [{"key": "host", "type": "string", "default": "h"}]}
    beside = {"name": "U", "fields": [None, {"key": "cpu", "type": "number", "default": 2}]}
    sections = [good, SKIPPED_SECTIONS[shape], beside]
    context, _ = _recipe_context({"sections": sections})
    assert (context["HERD_host"], context["HERD_cpu"]) == ("h", 2)
    assert set(context) == set(context.written) | {"HERD_host", "HERD_cpu"}


@pytest.mark.parametrize("shape", list(UNNAMED_SECTIONS))
def test_a_recipes_context_is_built_from_a_template_that_does_not_name_its_fields(shape):
    context, secret_keys = _recipe_context(UNNAMED_SECTIONS[shape])
    good = {"HERD_host"} if shape == "a good section beside a bad one" else set()
    assert set(context) == set(context.written) | good
    assert secret_keys == set()


@pytest.mark.parametrize("sections", [None, "text", 7, {"fields": [{"key": "x"}]}])
def test_a_recipes_context_reads_no_field_from_sections_that_are_no_list(sections):
    context, _ = _recipe_context({"sections": sections})
    assert set(context) == set(context.written)
