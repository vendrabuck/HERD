"""The ONE list of field keys a template may not add: names a driver's context reserves (#1785).

The execution service hands a driver one flat context. Every template field arrives as
`HERD_<key>` first; the service then writes names of its own over them, and the sandbox
copies the context into the child's environment upper-cased, beside variables of its
own. A field keyed with one of those names (in any case) is stored on the device and
shown in the user interface, while the driver may receive another value in its place.
Inventory therefore refuses such a key when a template adds it (INV-TPL-5); a stored
template that already has one keeps it, and what its driver then receives is stated in
`docs/DRIVERS.md`, Execution metadata.

Where each name is written:

- `build_context` (every driver call on a device): `device_id`, `device_name`,
  `connection_type`, `reservation_id`, `user_id`;
- `_build_recipe_context` (a recipe run for a dynamic template): `hypervisor_endpoint`,
  `hypervisor_type`, `request_id`, `reservation_id`, `user_id`, and `secret_<key>` for
  each key of the hypervisor's secret value;
- `execute_driver_method` (the child's environment): `HERD_TRANSCRIPT_PATH` and
  `HERD_SANDBOX_RLIMITS`.

`services/execution/tests/test_driver_context_metadata_keys.py` reads the names those
three places write, by an AST scan of the execution service's `app/` checked against
real calls, and fails, naming the key and the side to edit, unless `RESERVED_FIELD_KEYS`
equals them exactly; it also fails on a `HERD_` key written into a dict anywhere else in
that `app/`, except a dict no driver receives that its `NOT_A_DRIVER_CONTEXT` table
lists. Its module docstring lists what the scan cannot see.
"""

from __future__ import annotations

from collections.abc import Iterable

# Lower case; a key is compared case-insensitively, since the child's environment
# carries every context key upper-cased.
RESERVED_FIELD_KEYS = frozenset(
    {
        "connection_type",
        "device_id",
        "device_name",
        "hypervisor_endpoint",
        "hypervisor_type",
        "request_id",
        "reservation_id",
        "sandbox_rlimits",
        "transcript_path",
        "user_id",
    }
)

# The recipe context's secret entries are `HERD_secret_<key>`, one per key of the
# hypervisor's secret value, so on a dynamic template every key with this prefix is
# reserved. A device template's fields never meet the secrets, so it may use the prefix.
RESERVED_DYNAMIC_FIELD_KEY_PREFIX = "secret_"

# Only these template types' fields reach a driver; a port template's never do.
DRIVER_TEMPLATE_TYPES = ("device", "dynamic")

RESERVED_FIELD_KEYS_DETAIL_PREFIX = "Field keys reserved for driver context: "


def reserved_field_keys(keys: Iterable[str], template_type: str) -> list[str]:
    """The keys among `keys` that a template of `template_type` may not add.

    Each refused key is listed once, as written, in the order it first appears.
    """
    if template_type not in DRIVER_TEMPLATE_TYPES:
        return []
    refused: list[str] = []
    for key in keys:
        folded = key.lower()
        reserved = folded in RESERVED_FIELD_KEYS or (
            template_type == "dynamic" and folded.startswith(RESERVED_DYNAMIC_FIELD_KEY_PREFIX)
        )
        if reserved and key not in refused:
            refused.append(key)
    return refused


def reserved_field_keys_detail(keys: Iterable[str]) -> str:
    """The refusal text naming `keys`: `Field keys reserved for driver context: <keys>`."""
    return RESERVED_FIELD_KEYS_DETAIL_PREFIX + ", ".join(keys)
