"""What the driver child's environment holds when two stored keys differ only in case.

Inventory refuses a `device` or `dynamic` template that adds two field keys differing
only in case (INV-TPL-32, #1802), since the sandbox names every environment variable
by `folded_key` (`str.upper`). Three ways such keys still reach one driver call, each
stated in `docs/DRIVERS.md` ("Field keys that differ only in case") and pinned here
through the real chain a run takes (`build_context` or `_build_recipe_context`, then
`extract_password_keys`, then `context_to_env_vars`), in both stored orders:

1. a template stored with such a pair before the rule: the variable holds the value of
   the key that comes later in the context, which for a device is the order of its
   stored `field_data` and for a recipe the template's section and field order; a pair
   where one field is password-typed has no variable at all;
2. a dynamic instance whose recipe returned a key that differs only in case from a
   template field: the same later-wins rule, over the instance's stored `field_data`;
3. a device whose stored `field_data` holds a key the device template does not define
   beside a field it does: the variable holds the field's value in either order, since
   the undefined key is withheld by its own key (#1825).

In every case the context file the driver's constructor reads keeps both entries.
"""

import uuid

import pytest
from app.services.driver_sandbox import context_to_env_vars
from app.services.execution_service import build_context, extract_password_keys
from app.services.nats_consumer import _build_recipe_context


def _template(template_type: str, *fields: tuple[str, str], default: bool = False) -> dict:
    return {
        "template_type": template_type,
        "sections": [
            {
                "name": "S",
                "fields": [
                    {"key": key, "label": key, "type": field_type}
                    | ({"default": f"default-{key}"} if default else {})
                    for key, field_type in fields
                ],
            }
        ],
    }


def _device_run(template: dict, field_data: dict) -> tuple[dict, dict]:
    """(the context file's entries, the child's environment) for one device call."""
    context = build_context({"field_data": field_data, "name": "d"}, uuid.uuid4(), uuid.uuid4())
    env = context_to_env_vars(context, extract_password_keys(template, context))
    return dict(context), env


_ORDERS = [("ip", "IP"), ("IP", "ip")]


@pytest.mark.parametrize("template_type", ["device", "dynamic"])
@pytest.mark.parametrize("order", _ORDERS, ids=["lower-first", "upper-first"])
def test_a_stored_pair_of_fields_gives_the_variable_the_later_stored_value(template_type, order):
    template = _template(template_type, ("ip", "string"), ("IP", "string"))
    field_data = {key: f"value-of-{key}" for key in order}
    context, env = _device_run(template, field_data)
    assert env["HERD_IP"] == f"value-of-{order[-1]}"
    assert (context["HERD_ip"], context["HERD_IP"]) == ("value-of-ip", "value-of-IP")


@pytest.mark.parametrize("template_type", ["device", "dynamic"])
@pytest.mark.parametrize("order", [("pw", "PW"), ("PW", "pw")], ids=["password-first", "last"])
def test_a_stored_pair_with_a_password_field_has_no_variable(template_type, order):
    template = _template(template_type, ("pw", "password"), ("PW", "string"))
    context, env = _device_run(template, {key: f"value-of-{key}" for key in order})
    assert "HERD_PW" not in env
    assert (context["HERD_pw"], context["HERD_PW"]) == ("value-of-pw", "value-of-PW")


@pytest.mark.parametrize("order", _ORDERS, ids=["field-first", "recipe-key-first"])
def test_a_recipe_key_beside_a_template_field_gives_the_later_stored_value(order):
    """A dynamic instance's `field_data` is the recipe's answer in its own order, with
    the template's defaults added after it for fields it left out (inventory's
    `validate_field_data`); the recipe's key `IP` is not a template field."""
    template = _template("dynamic", ("ip", "string"))
    field_data = {key: f"value-of-{key}" for key in order}
    context, env = _device_run(template, field_data)
    assert env["HERD_IP"] == f"value-of-{order[-1]}"
    assert (context["HERD_ip"], context["HERD_IP"]) == ("value-of-ip", "value-of-IP")


@pytest.mark.parametrize("order", _ORDERS, ids=["field-first", "undefined-key-first"])
def test_a_key_a_device_template_does_not_define_never_takes_the_fields_variable(order):
    template = _template("device", ("ip", "string"))
    field_data = {key: f"value-of-{key}" for key in order}
    context, env = _device_run(template, field_data)
    assert env["HERD_IP"] == "value-of-ip"
    assert (context["HERD_ip"], context["HERD_IP"]) == ("value-of-ip", "value-of-IP")


@pytest.mark.parametrize("order", _ORDERS, ids=["lower-first", "upper-first"])
def test_a_recipe_context_gives_the_variable_the_later_fields_default(order):
    template = _template("dynamic", *[(key, "string") for key in order], default=True)
    context, password_keys = _build_recipe_context(
        template,
        {"endpoint": "https://hv.example", "hypervisor_type": "proxmox"},
        {},
        str(uuid.uuid4()),
        str(uuid.uuid4()),
        str(uuid.uuid4()),
    )
    env = context_to_env_vars(context, password_keys)
    assert env["HERD_IP"] == f"default-{order[-1]}"
    assert (context["HERD_ip"], context["HERD_IP"]) == ("default-ip", "default-IP")
