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


def test_a_recipe_attribute_spelled_with_a_dotless_i_is_one_key_with_a_password_field():
    """`folded_key` is `str.upper`, the environment's own naming: `pın` and `pin`
    are one variable, so on a dynamic template `pın` is withheld and masked like the
    `pin` password field, as inventory and the assistant's tools treat it."""
    template = {
        "template_type": "dynamic",
        "sections": [{"fields": [{"key": "pin", "type": "password"}]}],
    }
    context = build_context(
        {"field_data": {"pin": "1234", "pın": "5678", "mgmt": "10.0.0.9"}},
        uuid.uuid4(),
        uuid.uuid4(),
    )
    keys = extract_password_keys(template, context)
    stored = redact_context_for_logging(context, keys)
    env = context_to_env_vars(context, exclude=keys)
    assert (stored["HERD_pin"], stored["HERD_pın"], stored["HERD_mgmt"]) == (
        MASK,
        MASK,
        "10.0.0.9",
    )
    assert {"1234", "5678"}.isdisjoint(env.values())
    assert env["HERD_MGMT"] == "10.0.0.9"


# --- PasswordKeys: what each set operation keeps ------------------------------------


def test_password_keys_keeps_exact_through_a_union_either_way():
    keys = PasswordKeys({"HERD_pw"}, {"HERD_HOST"})
    for union in (keys | {"HERD_secret_x"}, {"HERD_secret_x"} | keys, keys | frozenset()):
        assert isinstance(union, PasswordKeys)
        assert union.exact == {"HERD_HOST"}
    assert (keys | {"HERD_secret_x"}).any_case() == {"HERD_pw", "HERD_secret_x"}
    assert set(keys) == {"HERD_pw", "HERD_HOST"}


def test_a_key_given_both_ways_is_matched_in_any_case():
    keys = PasswordKeys({"HERD_pw"}, {"HERD_pw", "HERD_old"})
    assert keys.exact == {"HERD_old"}
    joined = PasswordKeys((), {"HERD_old"}) | {"HERD_old"}
    assert joined.exact == frozenset()
    context = {"HERD_old": "v", "HERD_Old": "w"}
    assert withheld_context_keys(context, PasswordKeys((), {"HERD_old"})) == {"HERD_old"}
    assert withheld_context_keys(context, joined) == {"HERD_old", "HERD_Old"}


def test_any_other_set_operation_matches_every_member_in_any_case():
    """A plain set made from it withholds more, never less."""
    context = {"HERD_host": "typed", "HERD_HOST": "untyped"}
    keys = PasswordKeys((), {"HERD_HOST"})
    assert withheld_context_keys(context, keys) == {"HERD_HOST"}
    for plain in (set(keys), keys.copy(), keys & {"HERD_HOST"}, keys - set()):
        assert not isinstance(plain, PasswordKeys)
        assert withheld_context_keys(context, plain) == {"HERD_host", "HERD_HOST"}
