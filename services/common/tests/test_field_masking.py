"""The ONE rule for which stored field values are treated as password-typed.

`herd_common.field_masking.keys_treated_as_password` is what inventory's non-admin
reads (INV-RED-1, INV-RED-4), execution's password exclusion (CFG-EXEC-7, CFG-SBX-3),
and the AI assistant's device tools (AI-TOOL-4) ask. This file pins the rule itself
over every key history a stored key can have against its template, on a device, a
port, and a dynamic template, and over malformed templates.
"""

import pytest
from herd_common.field_masking import (
    defined_field_types,
    keys_treated_as_password,
    password_field_keys,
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


def test_on_a_dynamic_template_an_undefined_key_is_shown_unless_it_spells_a_password_key():
    """A dynamic template's instance stores the recipe's returned attributes without
    a template field (docs/DRIVERS.md, Credentials in returned field_data): those are
    returned as stored, except a key equal to a password field's key in another
    case."""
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


@pytest.mark.parametrize("sections", [None, [], "text", 7, {"fields": []}])
def test_a_template_that_defines_no_field_treats_every_key_as_password(sections):
    assert keys_treated_as_password(sections, "device", ["a", "b"]) == {"a", "b"}
    assert keys_treated_as_password(sections, "dynamic", ["a", "b"]) == set()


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
    assert keys_treated_as_password(sections, "device", ["kept", "x", "7", ""]) == {"x", "7", ""}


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
