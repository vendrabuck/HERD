"""The ONE rule for which stored field values are treated as password-typed.

`herd_common.field_masking.keys_treated_as_password` is what inventory's non-admin
reads (INV-RED-1, INV-RED-4), execution's password exclusion (CFG-EXEC-7, CFG-SBX-3),
and the AI assistant's device tools (AI-TOOL-4) ask. This file pins the rule itself
over every key history a stored key can have against its template, on a device, a
port, and a dynamic template, and over malformed templates.
"""

import pytest
from herd_common.field_masking import (
    FIELDS_UNKNOWN,
    NON_PASSWORD_FIELD_TYPES,
    any_case_match,
    defined_field_types,
    folded_key,
    is_password_type,
    keys_treated_as_password,
    password_field_keys,
    password_keys_not_kept,
    sections_name_their_fields,
)

SECTIONS = [
    {
        "name": "Access",
        "fields": [
            {"key": "admin_password", "type": "password"},
            {"key": "host", "type": "string"},
            {"key": "port", "type": "number"},
            {"key": "enabled", "type": "boolean"},
            {"key": "mode", "type": "dropdown", "options": ["a", "b"]},
            {"key": "password_hint", "type": "string"},
        ],
    }
]

# Each stored key's history against SECTIONS, and whether a device or port template
# treats it as password-typed.
HISTORY = {
    "admin_password": ("current password field", True),
    "host": ("current string field", False),
    "port": ("current number field", False),
    "enabled": ("current boolean field", False),
    "mode": ("current dropdown field", False),
    "password_hint": ("current string field named like a password", False),
    "password": ("renamed away (password to admin_password)", True),
    "Admin_Password": ("re-cased (admin_password to Admin_Password)", True),
    "enable_secret": ("removed from the template", True),
    "Host": ("a current string field's key in another case", True),
    "never_typed": ("never in any template", True),
}


@pytest.mark.parametrize("template_type", ["device", "port", None, "unknown-type"])
def test_every_key_history_on_a_device_or_port_template(template_type):
    treated = keys_treated_as_password(SECTIONS, template_type, list(HISTORY))
    assert treated == {key for key, (_, masked) in HISTORY.items() if masked}


def test_a_field_retyped_from_password_to_text_is_shown_as_text():
    """Retyping is the template's current word: a key the template now defines as
    a field of another type is that type."""
    retyped = [{"fields": [{"key": "secret", "type": "string"}]}]
    assert keys_treated_as_password(retyped, "device", ["secret"]) == set()
    as_password = [{"fields": [{"key": "secret", "type": "password"}]}]
    assert keys_treated_as_password(as_password, "device", ["secret"]) == {"secret"}


def test_on_a_dynamic_template_an_undefined_key_is_kept_as_stored_unless_it_spells_a_password_key():
    """A dynamic template's instance stores the recipe's returned attributes without
    a template field (docs/DRIVERS.md, Credentials in returned field_data): those are
    kept as stored, except a key equal to a password field's key in another case."""
    keys = [
        "admin_password",
        "Admin_Password",
        "ADMIN_PASSWORD",
        "host",
        "Host",
        "mgmt_address",
        "image",
        "password",
    ]
    assert keys_treated_as_password(SECTIONS, "dynamic", keys) == {
        "admin_password",
        "Admin_Password",
        "ADMIN_PASSWORD",
    }


GOOD_FIELD = {"key": "host", "type": "string"}
GOOD_SECTION = {"name": "S", "fields": [GOOD_FIELD]}

# Every shape of `sections` that does not name the template's fields. A template read
# that carries no `sections` key reaches the rule as None, like a stored null.
UNNAMED_SECTIONS = {
    "null or missing": None,
    "empty list": [],
    "text": "text",
    "number": 7,
    "boolean": True,
    "object": {"fields": [GOOD_FIELD]},
    "a section that is not an object": ["not a section"],
    "a null section": [None],
    "a section without fields": [{"name": "S"}],
    "fields null": [{"name": "S", "fields": None}],
    "fields an object": [{"name": "S", "fields": {"key": "x", "type": "string"}}],
    "fields text": [{"name": "S", "fields": "x"}],
    "a field that is not an object": [{"name": "S", "fields": ["not a field"]}],
    "a field without a key": [{"name": "S", "fields": [{"type": "password"}]}],
    "a field with an empty key": [{"name": "S", "fields": [{"key": "", "type": "string"}]}],
    "a field whose key is no text": [{"name": "S", "fields": [{"key": 7, "type": "string"}]}],
    "a good section beside a bad one": [GOOD_SECTION, {"name": "T"}],
    "a good field beside a bad one": [{"name": "S", "fields": [GOOD_FIELD, {"key": None}]}],
}
TEMPLATE_TYPES = ["device", "port", "dynamic", None, "another"]


@pytest.mark.parametrize("template_type", TEMPLATE_TYPES)
@pytest.mark.parametrize("shape", list(UNNAMED_SECTIONS))
def test_sections_that_do_not_name_their_fields_are_the_third_answer(shape, template_type):
    """`FIELDS_UNKNOWN`, on every template type and for any keys, no key included, and
    never a set."""
    sections = UNNAMED_SECTIONS[shape]
    assert not sections_name_their_fields(sections)
    for keys in (["admin_password", "host"], []):
        assert keys_treated_as_password(sections, template_type, keys) is FIELDS_UNKNOWN


# Every shape that does name them, a template with no password field and one with no
# field at all included.
NAMED_SECTIONS = {
    "one text field": [GOOD_SECTION],
    "a section with an empty list of fields": [{"name": "S", "fields": []}],
    "a field without a type": [{"name": "S", "fields": [{"key": "host"}]}],
    "a field of an unknown type": [{"name": "S", "fields": [{"key": "host", "type": "x"}]}],
    "a section without a name": [{"fields": [GOOD_FIELD]}],
    "two sections": [GOOD_SECTION, {"name": "T", "fields": [{"key": "p", "type": "password"}]}],
}


@pytest.mark.parametrize("template_type", TEMPLATE_TYPES)
@pytest.mark.parametrize("shape", list(NAMED_SECTIONS))
def test_sections_that_name_their_fields_are_answered_with_a_set(shape, template_type):
    sections = NAMED_SECTIONS[shape]
    assert sections_name_their_fields(sections)
    assert isinstance(keys_treated_as_password(sections, template_type, ["host", "p"]), set)
    assert keys_treated_as_password(sections, template_type, []) == set()


def test_no_password_field_is_an_empty_set_and_not_the_third_answer():
    """An honest template with one section and no password field treats its field's
    value as shown, on every template type."""
    for template_type in TEMPLATE_TYPES:
        assert keys_treated_as_password([GOOD_SECTION], template_type, ["host"]) == set()
    no_fields = [{"name": "S", "fields": []}]
    assert keys_treated_as_password(no_fields, "dynamic", ["mgmt"]) == set()
    assert keys_treated_as_password(no_fields, "device", ["mgmt"]) == {"mgmt"}


def test_the_third_answer_cannot_be_used_as_a_set():
    """`in`, iteration, and the set operations raise on it, and it is truthy."""
    assert FIELDS_UNKNOWN
    assert FIELDS_UNKNOWN != set()
    with pytest.raises(TypeError):
        "k" in FIELDS_UNKNOWN  # noqa: B015
    with pytest.raises(TypeError):
        list(FIELDS_UNKNOWN)
    with pytest.raises(TypeError):
        {"k"} - FIELDS_UNKNOWN
    with pytest.raises(TypeError):
        {"k"} | FIELDS_UNKNOWN


@pytest.mark.parametrize("shape", ["null or missing", "empty list", "text"])
def test_stored_sections_that_name_no_field_hold_no_password_key_to_keep(shape):
    """An admin's update can replace them (INV-TPL-34)."""
    assert password_keys_not_kept(UNNAMED_SECTIONS[shape], [GOOD_SECTION]) == []


def test_malformed_sections_and_fields_define_nothing():
    sections = [
        "not a section",
        {"name": "no fields"},
        {"name": "fields not a list", "fields": {"key": "x", "type": "string"}},
        {
            "name": "odd fields",
            "fields": [
                "not a field",
                {"type": "string"},
                {"key": "", "type": "string"},
                {"key": 7, "type": "string"},
                {"key": "kept", "type": "string"},
            ],
        },
    ]
    assert defined_field_types(sections) == {"kept": "string"}


def test_a_key_defined_twice_is_password_if_either_definition_is():
    for order in ("password first", "password last"):
        fields = [{"key": "k", "type": "string"}, {"key": "k", "type": "password"}]
        if order == "password first":
            fields.reverse()
        sections = [{"fields": fields}]
        assert defined_field_types(sections) == {"k": "password"}
        assert keys_treated_as_password(sections, "device", ["k"]) == {"k"}
        assert password_field_keys(sections) == {"k"}


def test_password_field_keys_names_only_password_typed_keys():
    assert password_field_keys(SECTIONS) == {"admin_password"}
    assert password_field_keys(None) == set()


def test_only_the_given_keys_are_answered():
    assert keys_treated_as_password(SECTIONS, "device", []) == set()
    assert keys_treated_as_password(SECTIONS, "device", ["host"]) == set()


# --- field types: only the known non-password types are shown ---------------------


@pytest.mark.parametrize(
    "field_type", [None, "", "secret", "Password", "STRING", 7, ["string"], {"t": 1}]
)
def test_a_field_whose_type_is_missing_or_not_a_known_type_counts_as_password(field_type):
    field = {"key": "k"}
    if field_type is not None:
        field["type"] = field_type
    sections = [{"fields": [field]}]
    assert is_password_type(field_type)
    assert keys_treated_as_password(sections, "device", ["k", "K"]) == {"k", "K"}
    assert keys_treated_as_password(sections, "dynamic", ["k", "K", "other"]) == {"k", "K"}
    assert password_field_keys(sections) == {"k"}


@pytest.mark.parametrize("field_type", sorted(NON_PASSWORD_FIELD_TYPES))
def test_each_known_non_password_type_is_shown(field_type):
    sections = [{"fields": [{"key": "k", "type": field_type}]}]
    assert not is_password_type(field_type)
    assert keys_treated_as_password(sections, "device", ["k"]) == set()
    assert password_field_keys(sections) == set()


def test_the_known_non_password_types():
    assert NON_PASSWORD_FIELD_TYPES == {"string", "number", "boolean", "dropdown"}


def test_a_key_defined_twice_keeps_a_definition_with_no_type_as_password():
    for fields in (
        [{"key": "k", "type": "string"}, {"key": "k"}],
        [{"key": "k"}, {"key": "k", "type": "string"}],
    ):
        assert keys_treated_as_password([{"fields": fields}], "device", ["k"]) == {"k"}


# --- "in another case" is one comparison, under either fold -----------------------
#
# `any_case_match` joins two keys when `str.upper` gives them one form or `str.casefold`
# does. `str.upper` maps dotless i (U+0131) to I, which `str.casefold` keeps; it maps
# long s (U+017F) to S, as `str.casefold` maps it to s; and it keeps the Kelvin sign
# (U+212A) as it is, which `str.casefold` maps to k. So `p\u0131n` is `pin` in another
# case by `str.upper` alone, `\u212aey` is `key` by `str.casefold` alone, and
# `pa\u017f\u017fword` is `password` by both. A capital I with a dot (U+0130) is `I` or
# `i` under neither fold, so `p\u0130n` is another key than `pin`.

ONE_KEY = {
    "dotless i, joined by upper only": ("p\u0131n", "pin"),
    "Kelvin sign, joined by casefold only": ("\u212aey", "key"),
    "long s, joined by both": ("pa\u017f\u017fword", "password"),
    "sharp s, joined by both": ("pa\u00dfword", "password"),
    "ASCII case, joined by both": ("PaSsWoRd", "password"),
}
TWO_KEYS = {
    "capital I with a dot, joined by neither": ("p\u0130n", "pin"),
    "another key": ("pin2", "pin"),
}


@pytest.mark.parametrize("case", list(ONE_KEY))
def test_a_key_that_either_fold_joins_to_a_password_fields_key_is_that_key_in_another_case(
    case,
):
    stored, field = ONE_KEY[case]
    assert any_case_match([field])(stored)
    sections = [{"fields": [{"key": field, "type": "password"}]}]
    assert keys_treated_as_password(sections, "dynamic", [stored]) == {stored}


@pytest.mark.parametrize("case", list(TWO_KEYS))
def test_a_key_that_neither_fold_joins_is_another_key(case):
    stored, field = TWO_KEYS[case]
    assert not any_case_match([field])(stored)
    sections = [{"fields": [{"key": field, "type": "password"}]}]
    assert keys_treated_as_password(sections, "dynamic", [stored]) == set()


def test_each_fold_alone_misses_a_key_the_other_joins():
    """Why the comparison takes both: neither fold alone joins every case above."""
    assert folded_key("p\u0131n") == folded_key("pin")
    assert "p\u0131n".casefold() != "pin".casefold()
    assert "\u212aey".casefold() == "key".casefold()
    assert folded_key("\u212aey") != folded_key("key")


def test_any_case_match_reads_its_keys_once_and_matches_a_key_itself():
    match = any_case_match(key for key in ["pin", "key"])
    assert match("pin") and match("PIN") and match("Key")
    assert not match("pins")
    assert not any_case_match([])("pin")


def test_folded_key_is_the_environment_variable_form():
    for key in ("ip", "p\u0131n", "pa\u00dfword", "\u212aey", "Mixed_Case"):
        assert folded_key(key) == key.upper()


# --- which password fields a template update keeps (INV-TPL-31) ---------------------


def _field(key, field_type="password", **extra):
    return {"key": key, "label": key, "type": field_type, **extra}


STORED = [
    {"name": "Access", "fields": [_field("root_password"), _field("host", "string")]},
    {"name": "Other", "fields": [_field("api_key"), _field("image", "dropdown", options=["a"])]},
]


def _with(section_fields: list[list[dict]]) -> list[dict]:
    return [{"name": f"S{i}", "fields": fields} for i, fields in enumerate(section_fields)]


# change: (new sections, the stored password keys not kept)
CHANGES = {
    "nothing changed": (STORED, []),
    "removed": (
        _with([[_field("host", "string")], [_field("api_key"), _field("image", "string")]]),
        ["root_password"],
    ),
    "renamed": (
        _with([[_field("admin_password"), _field("host", "string")], [_field("api_key")]]),
        ["root_password"],
    ),
    "re-cased": (
        _with([[_field("Root_Password"), _field("host", "string")], [_field("api_key")]]),
        ["root_password"],
    ),
    "both removed": (_with([[_field("host", "string")]]), ["api_key", "root_password"]),
    "reordered": (
        _with([[_field("host", "string"), _field("root_password")], [_field("api_key")]]),
        [],
    ),
    "moved between sections": (
        _with([[_field("host", "string")], [_field("api_key"), _field("root_password")]]),
        [],
    ),
    "sections reordered": (list(reversed(STORED)), []),
    "label, default, and required changed": (
        _with(
            [
                [_field("root_password", label="Root", default="x", required=True)],
                [_field("api_key", label="Key")],
            ]
        ),
        [],
    ),
    "a field added": (
        _with([[_field("root_password"), _field("api_key"), _field("new_one", "string")]]),
        [],
    ),
    "a non-password field removed or retyped": (
        _with([[_field("root_password"), _field("api_key"), _field("image", "number")]]),
        [],
    ),
    "a duplicate key of another type beside the password field": (
        _with([[_field("root_password")], [_field("root_password", "string"), _field("api_key")]]),
        [],
    ),
    "the duplicate kept, the password definition removed": (
        _with([[_field("root_password", "string")], [_field("api_key")]]),
        ["root_password"],
    ),
    "a duplicate password definition removed": (
        _with([[_field("root_password"), _field("api_key")]]),
        [],
    ),
}
for _type in sorted(NON_PASSWORD_FIELD_TYPES):
    CHANGES[f"retyped to {_type}"] = (
        _with(
            [
                [
                    _field(
                        "root_password",
                        _type,
                        **({"options": ["a"]} if _type == "dropdown" else {}),
                    )
                ],
                [_field("api_key")],
            ]
        ),
        ["root_password"],
    )


@pytest.mark.parametrize("change", list(CHANGES))
def test_each_change_to_a_templates_fields_keeps_or_drops_its_password_keys(change):
    new_sections, not_kept = CHANGES[change]
    assert password_keys_not_kept(STORED, new_sections) == not_kept


def test_a_duplicate_stored_key_is_one_password_key():
    stored = _with([[_field("pw")], [_field("pw")]])
    assert password_keys_not_kept(stored, _with([[_field("pw")]])) == []
    assert password_keys_not_kept(stored, _with([[_field("other")]])) == ["pw"]


def test_a_stored_template_with_no_password_field_keeps_everything():
    stored = _with([[_field("host", "string")]])
    assert password_keys_not_kept(stored, _with([[_field("x", "number")]])) == []
    assert password_keys_not_kept(None, _with([[_field("x")]])) == []
