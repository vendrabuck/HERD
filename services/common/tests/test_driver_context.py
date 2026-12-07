"""The field keys a template may not add: the reserved names of a driver's context
(#1785, INV-TPL-5), and keys that differ only in case (#1802, INV-TPL-32).

Which names are reserved is pinned against the code that writes them by
`services/execution/tests/test_driver_context_metadata_keys.py`; this file pins the
rule's own shape: the case folding, the dynamic-only prefix, the template types it
applies to, and the order and repetition of what it returns.
"""

import itertools

import pytest
from herd_common.driver_context import (
    RESERVED_FIELD_KEYS,
    case_colliding_field_keys,
    case_colliding_field_keys_detail,
    reserved_field_keys,
    reserved_field_keys_detail,
)
from herd_common.field_masking import any_case_match, folded_key, keys_differing_only_in_case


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


# --- field keys that differ only in case (#1802, INV-TPL-32) ---------------------

# Every spelling here is a different key; the classes are the keys that differ only in
# case. The Kelvin sign joins `k` only under `str.casefold`, the dotless i joins `i`
# only under `str.upper`: the grouping must join both, as the masking does.
KELVIN = chr(0x212A)
DOTLESS_I = chr(0x131)
_KEY_SPACE = ["ip", "IP", "Ip", "iP", "ip_", "ip1", "mask", "MASK", "k", KELVIN, "i", DOTLESS_I]


def _same_key_in_another_case(a: str, b: str) -> bool:
    return any_case_match([a])(b) or any_case_match([b])(a)


def _classes_by_brute_force(keys: list[str]) -> list[set[str]]:
    """The classes the pairwise `any_case_match` relation links, by repeated merging."""
    classes = [{key} for key in dict.fromkeys(keys)]
    merged = True
    while merged:
        merged = False
        for i in range(len(classes)):
            for j in range(i + 1, len(classes)):
                if any(_same_key_in_another_case(a, b) for a in classes[i] for b in classes[j]):
                    classes[i] |= classes.pop(j)
                    merged = True
                    break
            if merged:
                break
    return [c for c in classes if len(c) > 1]


@pytest.mark.parametrize("size", [2, 3])
def test_the_groups_are_the_classes_any_case_match_links(size):
    """Every subset of the key space, in every order of two and three keys: the groups
    are exactly what the masking's own comparison links, so the refusal is never looser
    than the masking."""
    for keys in itertools.permutations(_KEY_SPACE, size):
        groups = keys_differing_only_in_case(keys)
        assert sorted(map(sorted, groups)) == sorted(
            map(sorted, _classes_by_brute_force(list(keys)))
        ), keys


def test_keys_the_environment_folds_together_are_always_one_group():
    """Two keys `folded_key` joins are one variable in the driver child's environment."""
    for a, b in itertools.combinations(_KEY_SPACE, 2):
        if folded_key(a) == folded_key(b):
            [group] = keys_differing_only_in_case([a, b])
            assert set(group) == {a, b}


def test_each_fold_alone_joins_a_pair_the_grouping_keeps():
    assert keys_differing_only_in_case(["k", KELVIN]) == [["k", KELVIN]]
    assert keys_differing_only_in_case(["i", DOTLESS_I]) == [["i", DOTLESS_I]]


def test_groups_list_each_key_once_in_first_seen_order():
    keys = ["mask", "ip", "IP", "host", "ip", "MASK", "Ip", "IP"]
    assert keys_differing_only_in_case(keys) == [["mask", "MASK"], ["ip", "IP", "Ip"]]


def test_a_key_repeated_exactly_is_one_key():
    assert keys_differing_only_in_case(["ip", "ip", "host"]) == []


@pytest.mark.parametrize("template_type", ["device", "dynamic"])
def test_a_driver_template_reports_each_group(template_type):
    keys = ["ip", "host", "IP", "Mask", "mask"]
    assert case_colliding_field_keys(keys, template_type) == [["ip", "IP"], ["Mask", "mask"]]


@pytest.mark.parametrize("template_type", ["port", "other"])
def test_a_template_whose_fields_reach_no_driver_has_no_group(template_type):
    assert case_colliding_field_keys(["ip", "IP"], template_type) == []


def test_added_keeps_only_the_groups_holding_an_added_key():
    keys = ["ip", "IP", "mask", "MASK", "Ip"]
    assert case_colliding_field_keys(keys, "device", added={"Ip"}) == [["ip", "IP", "Ip"]]
    assert case_colliding_field_keys(keys, "device", added={"MASK"}) == [["mask", "MASK"]]
    assert case_colliding_field_keys(keys, "device", added={"host"}) == []
    assert case_colliding_field_keys(keys, "device", added=set()) == []


def test_the_detail_names_each_group():
    detail = case_colliding_field_keys_detail([["ip", "IP"], ["mask", "MASK"]])
    assert detail == "Field keys that differ only in case: ip, IP; mask, MASK"
