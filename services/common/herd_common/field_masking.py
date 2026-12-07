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
key as a field of a known type that is not `password` (`NON_PASSWORD_FIELD_TYPES`). A
field whose type is missing or is any other value counts as a `password` field. An
absent or malformed template defines no field, so every key of such a row is treated
as password-typed.

The one exception is a dynamic template's instance device. Its `field_data` also holds
what the recipe's `create_instance` returned, which inventory stores without a template
field (INV-DYN-3), and `docs/DRIVERS.md` ("Credentials in returned field_data") states
that such a key is returned as stored and that a recipe never returns a credential
under one. On a dynamic template a key the template does not define is therefore
treated as password-typed only when it equals one of the template's password field
keys in another case.

"In another case" is one comparison everywhere, `any_case_match`: two keys are the
same key in another case when `str.upper` gives them the same form or `str.casefold`
does. `folded_key` is `str.upper`, the form under which the driver child's environment
names a context entry (`driver_sandbox.context_to_env_vars`), so two keys it folds
together are one environment variable there; `casefold` also joins keys `str.upper`
keeps apart (the Kelvin sign and `k`), and `str.upper` joins keys `casefold` keeps
apart (a dotless i and `i`), so the decision is at least as strict as either fold.
`folded_key` stays the environment's naming; a masking decision never compares keys
by it alone. `keys_differing_only_in_case` groups keys by the same comparison: inventory
refuses a `device` or `dynamic` template that adds a field key in such a group
(`herd_common.driver_context.case_colliding_field_keys`, INV-TPL-32), so two fields of
one template are never one environment variable and never one key to the masking.

A dynamic template's password field cannot be removed, renamed, or retyped while an
instance device of it exists (`password_keys_not_kept`, asked by inventory's
`template_service.update_template`, INV-TPL-31), and that update and an instance
create are serialized on the template row, so a value an instance stores under one of
its template's password field keys stays under a key the template types as `password`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

DYNAMIC_TEMPLATE_TYPE = "dynamic"
# The field types a template may give a field other than `password` (the
# `FieldDefinition.type` literal in inventory's template schema). Any other type
# value, a missing one included, counts as `password`.
NON_PASSWORD_FIELD_TYPES = frozenset({"string", "number", "boolean", "dropdown"})


def is_password_type(field_type: Any) -> bool:
    """True unless `field_type` is one of `NON_PASSWORD_FIELD_TYPES`."""
    return not (isinstance(field_type, str) and field_type in NON_PASSWORD_FIELD_TYPES)


def folded_key(key: str) -> str:
    """The form the driver child's environment names a context entry by: `str.upper`,
    so keys it folds together are one environment variable there.

    Whether a key is another spelling of a password field's key is `any_case_match`,
    which also joins keys this form keeps apart.
    """
    return key.upper()


def any_case_match(keys: Iterable[str]) -> Callable[[str], bool]:
    """A test of whether a key is one of `keys`, in the same or in another case.

    THE comparison for "in another case" on every masking surface: a key matches when
    `folded_key` (`str.upper`) gives it the form of one of `keys`, or `str.casefold`
    does. Each fold joins some keys the other keeps apart (`str.upper` a dotless i and
    `i`, `str.casefold` the Kelvin sign and `k`), so a match under either is a match.
    """
    keys = list(keys)
    upper_forms = {folded_key(key) for key in keys}
    casefold_forms = {key.casefold() for key in keys}
    return lambda key: folded_key(key) in upper_forms or key.casefold() in casefold_forms


def keys_differing_only_in_case(keys: Iterable[str]) -> list[list[str]]:
    """The groups of different keys among `keys` that `any_case_match` joins.

    Two different keys are in one group when one matches the other in another case
    (`folded_key` gives them one form, or `str.casefold` does), or when a chain of
    such matches links them. A key repeated exactly counts once. Each group holds at
    least two keys, each once, in the order they first appear; the groups are in the
    order of their first key. Keys `folded_key` joins are always in one group, so two
    keys in different groups are never one variable in the driver child's environment.
    """
    distinct = list(dict.fromkeys(keys))
    parent = list(range(len(distinct)))

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    first_with_form: dict[tuple[str, str], int] = {}
    for index, key in enumerate(distinct):
        for form in (("upper", folded_key(key)), ("casefold", key.casefold())):
            other = first_with_form.setdefault(form, index)
            low, high = sorted((root(index), root(other)))
            parent[high] = low
    groups: dict[int, list[str]] = {}
    for index, key in enumerate(distinct):
        groups.setdefault(root(index), []).append(key)
    return [group for group in groups.values() if len(group) > 1]


def defined_field_types(sections: Any) -> dict[str, Any]:
    """Each field key the template's sections define, with the field's type.

    Malformed sections and fields are skipped, so a bad template never breaks a
    read; a key defined twice keeps the type of its first definition that counts
    as `password` (`is_password_type`), so a second definition cannot unmask it.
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
            if key in types and is_password_type(types[key]):
                continue
            types[key] = field.get("type")
    return types


def password_field_keys(sections: Any) -> set[str]:
    """The field keys the template's sections define as a field that counts as
    `password` (`is_password_type`)."""
    return {key for key, ftype in defined_field_types(sections).items() if is_password_type(ftype)}


def keys_treated_as_password(
    sections: Any, template_type: str | None, keys: Iterable[str]
) -> set[str]:
    """The keys among `keys` whose values are treated as password-typed.

    `sections` and `template_type` are the template's; `keys` are the stored keys of
    one device's or port's `field_data`. See the module docstring for the rule.
    """
    types = defined_field_types(sections)
    spells_a_password_key = any_case_match(
        key for key, ftype in types.items() if is_password_type(ftype)
    )
    dynamic = template_type == DYNAMIC_TEMPLATE_TYPE
    treated: set[str] = set()
    for key in keys:
        if key in types:
            if is_password_type(types[key]):
                treated.add(key)
            continue
        if not dynamic or spells_a_password_key(key):
            treated.add(key)
    return treated


def password_keys_not_kept(stored_sections: Any, new_sections: Any) -> list[str]:
    """The stored sections' password field keys that the new sections do not keep.

    A key is kept when the new sections still define that exact key, in any section,
    as a field that counts as `password` (`password_field_keys`). A key removed,
    renamed, re-cased (another key), or retyped to a non-password type is not kept.
    A field moved between sections or reordered, a changed label, default, or
    `required`, and an added field all keep every key. Sorted.
    """
    return sorted(password_field_keys(stored_sections) - password_field_keys(new_sections))
