"""Which stored field values are treated as password-typed: the ONE rule.

A device's or port's `field_data` is a JSON object keyed by its template's field keys.
Inventory does not rewrite stored rows when a template changes, so a stored row may
hold a key its template no longer defines (the field was renamed, re-cased, removed,
or retyped). Every place where a field's type decides what is shown, stored, logged,
or handed to a driver asks this module which keys to treat as password-typed:

- inventory's non-admin device and port reads mask them
  (`app.services.field_redaction`, INV-RED-1, INV-RED-4);
- execution keeps them out of the driver child's environment and masks them in a
  run's stored input (`execution_service.extract_password_keys`,
  `driver_sandbox.withheld_context_keys`, CFG-EXEC-7, CFG-SBX-3);
- the AI assistant's device and port tools drop them (`tools._strip_password_fields`,
  AI-TOOL-4).

The rule: a key is treated as password-typed unless the template defines that exact
key as a field of a type that is not `password`. An absent or malformed template
defines no field, so every key of such a row is treated as password-typed.

The one exception is a dynamic template's instance device. Its `field_data` also holds
what the recipe's `create_instance` returned, which inventory stores without a template
field (INV-DYN-3), and `docs/DRIVERS.md` ("Credentials in returned field_data") states
that such a key is returned as stored and that a recipe never returns a credential
under one. On a dynamic template a key the template does not define is therefore
treated as password-typed only when it equals one of the template's `password` field
keys in another case.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

PASSWORD_FIELD_TYPE = "password"
DYNAMIC_TEMPLATE_TYPE = "dynamic"


def defined_field_types(sections: Any) -> dict[str, Any]:
    """Each field key the template's sections define, with the field's type.

    Malformed sections and fields are skipped, so a bad template never breaks a
    read; a key defined twice keeps the type of its first definition that is
    `password`, so a second definition cannot unmask it.
    """
    types: dict[str, Any] = {}
    if not isinstance(sections, list):
        return types
    for section in sections:
        if not isinstance(section, dict):
            continue
        fields = section.get("fields")
        if not isinstance(fields, list):
            continue
        for field in fields:
            if not isinstance(field, dict):
                continue
            key = field.get("key")
            if not isinstance(key, str) or not key:
                continue
            if types.get(key) == PASSWORD_FIELD_TYPE:
                continue
            types[key] = field.get("type")
    return types


def password_field_keys(sections: Any) -> set[str]:
    """The field keys the template's sections define as type `password`."""
    return {
        key for key, ftype in defined_field_types(sections).items() if ftype == PASSWORD_FIELD_TYPE
    }


def keys_treated_as_password(
    sections: Any, template_type: str | None, keys: Iterable[str]
) -> set[str]:
    """The keys among `keys` whose values are treated as password-typed.

    `sections` and `template_type` are the template's; `keys` are the stored keys of
    one device's or port's `field_data`. See the module docstring for the rule.
    """
    types = defined_field_types(sections)
    folded_password_keys = {
        key.casefold() for key, ftype in types.items() if ftype == PASSWORD_FIELD_TYPE
    }
    dynamic = template_type == DYNAMIC_TEMPLATE_TYPE
    treated: set[str] = set()
    for key in keys:
        if key in types:
            if types[key] == PASSWORD_FIELD_TYPE:
                treated.add(key)
            continue
        if not dynamic or key.casefold() in folded_password_keys:
            treated.add(key)
    return treated
