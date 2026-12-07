"""Masking of password-typed values on non-admin inventory reads.

One module owns the rule so device, port, and template reads cannot drift:
a stored field value treated as password-typed never leaves the service in
clear to a non-admin caller. Which stored keys are treated as password-typed is
decided by `herd_common.field_masking.keys_treated_as_password`: a key the
template defines as a field of type "password", and a key the template does not
define as a field of another type (on a dynamic template's instance device, only
one that equals a password field's key in another case). Device and port reads
mask the stored ``field_data`` value; template reads mask the field's
``default``, which a device created without a value for the field inherits.
Admin reads and the internal token-gated reads return values in clear.
"""

import copy
from typing import Any

from herd_common.field_masking import is_password_type, keys_treated_as_password
from herd_common.field_masking import password_field_keys as _password_field_keys

from app.models.template import DeviceTemplate

# Sentinel written over password-typed values on non-admin reads. Matches the
# config service's secret masking so the frontend renders a stable, obviously
# redacted value. The key is retained (only its value is replaced) so the
# response shape is unchanged for the UI.
REDACTED_VALUE = "********"


def password_field_keys(template: DeviceTemplate | None) -> set[str]:
    """Bare field keys the template defines as a field that counts as "password"
    (``is_password_type``).

    Defensive against malformed sections so a bad template never breaks a read.
    """
    if template is None:
        return set()
    return _password_field_keys(template.sections)


def masked_field_keys(template: DeviceTemplate | None, field_data: dict | None) -> set[str]:
    """The keys of one row's stored ``field_data`` that a non-admin read masks.

    THE decision for every device and port read: the keys
    ``keys_treated_as_password`` names for the row's template. A row with no
    template has every key masked.
    """
    if not field_data:
        return set()
    if template is None:
        return set(field_data)
    return keys_treated_as_password(template.sections, template.template_type, field_data)


def redact_row_field_data(template: DeviceTemplate | None, field_data: dict | None) -> dict:
    """A non-admin read's copy of one row's ``field_data``: every key
    ``masked_field_keys`` names, with a non-empty value, replaced by the sentinel."""
    stored = field_data or {}
    return redact_field_data(stored, masked_field_keys(template, stored))


def redact_field_data(field_data: dict, password_keys: set[str]) -> dict:
    """Replace truthy values under ``password_keys`` with the redaction sentinel.

    Empty/None values are left untouched so a redacted response never implies a
    secret exists where none was set.
    """
    if not password_keys:
        return field_data
    return {k: (REDACTED_VALUE if k in password_keys and v else v) for k, v in field_data.items()}


def redact_template_sections(sections: list[Any] | None) -> list[Any]:
    """Return a deep copy of ``sections`` with password-field defaults masked.

    Every field that counts as a password field (type "password", or a type that is
    missing or outside the known non-password types, ``is_password_type``) whose
    ``default`` is a non-empty string gets the sentinel in its place; an empty or
    null default is left as it is, so a masked default always means a default is
    set. Other fields are untouched.
    The input, which is the stored ORM value, is never mutated. Malformed
    sections and fields pass through unchanged, as in password_field_keys.
    """
    redacted = copy.deepcopy(sections) if sections else []
    for section in redacted:
        if not isinstance(section, dict):
            continue
        fields = section.get("fields")
        if not isinstance(fields, list):
            continue
        for field in fields:
            if not isinstance(field, dict) or not is_password_type(field.get("type")):
                continue
            default = field.get("default")
            if isinstance(default, str) and default:
                field["default"] = REDACTED_VALUE
    return redacted
