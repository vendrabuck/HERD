"""The reserved field keys of a driver's context (#1785, INV-TPL-5).

Which names are reserved is pinned against the code that writes them by
`services/execution/tests/test_driver_context_metadata_keys.py`; this file pins the
rule's own shape: the case folding, the dynamic-only prefix, the template types it
applies to, and the order and repetition of what it returns.
"""

import pytest
from herd_common.driver_context import (
    RESERVED_FIELD_KEYS,
    reserved_field_keys,
    reserved_field_keys_detail,
)


@pytest.mark.parametrize("template_type", ["device", "dynamic"])
@pytest.mark.parametrize("name", sorted(RESERVED_FIELD_KEYS))
def test_a_reserved_name_is_refused_in_every_case(template_type, name):
    spellings = [name, name.upper(), name.capitalize()]
    assert reserved_field_keys(spellings, template_type) == spellings


@pytest.mark.parametrize("template_type", ["device", "dynamic"])
@pytest.mark.parametrize(
    "key",
    [
        "device",
        "device_ids",
        "my_device_id",
        "user_id2",
        "userid",
        "secret",
        "secrets_file",
        "constructor",
        "__proto__",
        "HERD_device_id",
    ],
)
def test_a_name_that_only_resembles_a_reserved_one_is_not_refused(template_type, key):
    assert reserved_field_keys([key], template_type) == []


@pytest.mark.parametrize("key", ["secret_", "secret_token", "SECRET_TOKEN", "Secret_password"])
def test_the_secret_prefix_is_refused_on_a_dynamic_template_only(key):
    assert reserved_field_keys([key], "dynamic") == [key]
    assert reserved_field_keys([key], "device") == []


@pytest.mark.parametrize("template_type", ["port", "anything-else"])
def test_a_template_whose_fields_reach_no_driver_refuses_nothing(template_type):
    keys = [*sorted(RESERVED_FIELD_KEYS), "secret_token"]
    assert reserved_field_keys(keys, template_type) == []


def test_refused_keys_are_listed_once_each_in_first_seen_order():
    keys = ["ip", "user_id", "device_id", "ip", "user_id", "USER_ID"]
    assert reserved_field_keys(keys, "device") == ["user_id", "device_id", "USER_ID"]


def test_the_detail_names_every_refused_key():
    assert (
        reserved_field_keys_detail(["user_id", "device_id"])
        == "Field keys reserved for driver context: user_id, device_id"
    )
