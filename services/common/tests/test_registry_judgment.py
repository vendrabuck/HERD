"""A registry schema is judged as a published schema is: by the one budgeted judgment
(CFG-SCHEMA-17).

`validate_device_config` judges a config against the registry's schema for the device's
connection type with the judgment `test_published_schema_budget.py` holds to its steps,
caps, and ceiling. Three things follow, and each is tested here:

- it answers what the schema library answers for the registry's schemas, the refusal's
  text included, with the schema's own values shown and its pattern read as Python's
  `re` reads it;
- a config that needs more than a judgment's bounds is refused with one fixed text,
  whichever bound it was, since there is no other schema to go on to;
- a coroutine judges through `judge_on_a_worker`, on a worker thread and one at a time.

No test reads a clock that moves on its own: a bound is met by its count, or by a clock
the test drives.
"""

from __future__ import annotations

import asyncio
import random
import threading
from typing import Any

import jsonschema
import pytest
from herd_common import device_config
from herd_common.config_redaction import redact_command_text
from herd_common.device_config import (
    CONFIG_NOT_JUDGED_TEXT,
    CONFIG_SCHEMAS,
    PUBLISHED_SCHEMA_STEP_BUDGET,
    ConfigValidationError,
    _published_judgment,
    _published_pattern,
    _registry_best_match,
    _registry_pattern,
    _sanitize_published_schema,
    _StepBudgetSpent,
    judge_on_a_worker,
    registry_schema_for,
    schema_error_text,
    validate_device_config,
    validate_device_config_with_schema,
)

# Written into every config a refusal could quote: no text may carry it.
MARKER = "cfg-marker-5e1a"


def _steps(connection_type: str, config: dict[str, Any]) -> int:
    """The steps a judgment of `config` spends, with room to finish."""
    _, steps = _published_judgment(
        config, CONFIG_SCHEMAS[connection_type], budget=10**9, compile_pattern=_registry_pattern
    )
    return steps


def _assert_not_judged(exc: pytest.ExceptionInfo) -> None:
    assert str(exc.value) == f"device 'r1': {CONFIG_NOT_JUDGED_TEXT}"
    assert (exc.value.prefix, exc.value.reason) == ("device 'r1'", CONFIG_NOT_JUDGED_TEXT)
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None


def test_the_text_of_a_config_not_judged_is_the_documented_one():
    assert CONFIG_NOT_JUDGED_TEXT == (
        "config holds more than one schema check covers; send one with fewer or shorter values"
    )
    # Execution masks a stored reason: the text holds nothing the mask would cut.
    assert redact_command_text(CONFIG_NOT_JUDGED_TEXT)[0] == CONFIG_NOT_JUDGED_TEXT


# --- The bounds ----------------------------------------------------------------------


def _interface(index: int) -> dict[str, str]:
    return {
        "name": f"ge-0/0/{index}",
        "ip": f"10.{index // 65536}.{index // 256 % 256}.{index % 256}/32",
        "zone": "trust",
        "kind": "physical",
        "port": f"ge-0/0/{index}",
    }


def _route(index: int) -> dict[str, str]:
    return {
        "destination": f"10.{index // 65536}.{index // 256 % 256}.{index % 256}/32",
        "next_hop": "10.0.0.254",
        "interface": "ge-0/0/0",
    }


# For each connection type, a valid config that costs steps in every keyword it has.
VALID = {
    "Management": {"vlan": 4094, "ip": "1" * 64, "hostname": "h" * 128, "description": "d" * 500},
    "Layer 2 Switch": {
        "vlan_assignments": {f"ge-0/0/{i}": 1 + i for i in range(20)},
        "description": "d" * 500,
    },
    "Layer 3 Switch": {
        "interfaces": [_interface(i) for i in range(5)],
        "virtual_routers": [{"name": "default", "interfaces": ["ge-0/0/0", "ge-0/0/1"]}],
        "routes": [_route(i) for i in range(5)],
        "description": "d" * 500,
    },
}


def test_the_valid_configs_cover_every_registry_schema():
    assert set(VALID) == set(CONFIG_SCHEMAS)


@pytest.mark.parametrize("connection_type", list(CONFIG_SCHEMAS))
def test_a_config_that_costs_exactly_the_budget_is_judged_and_one_step_less_is_not(
    connection_type, monkeypatch
):
    config = VALID[connection_type]
    steps = _steps(connection_type, config)
    monkeypatch.setattr(device_config, "PUBLISHED_SCHEMA_STEP_BUDGET", steps)
    assert validate_device_config(connection_type, config, role="r1") is None
    monkeypatch.setattr(device_config, "PUBLISHED_SCHEMA_STEP_BUDGET", steps - 1)
    with pytest.raises(ConfigValidationError) as exc:
        validate_device_config(connection_type, config, role="r1")
    _assert_not_judged(exc)


# For each connection type, a config of `count` items, more than the step budget holds.
ITEMS = {
    "Management, fields the schema does not name": (
        "Management",
        lambda count: {f"{MARKER}-{i}": i for i in range(count)},
        200_000,
    ),
    "Layer 2 Switch, assignments": (
        "Layer 2 Switch",
        lambda count: {"vlan_assignments": {f"{MARKER}-{i}": 10 for i in range(count)}},
        30_000,
    ),
    "Layer 3 Switch, routes": (
        "Layer 3 Switch",
        lambda count: {"routes": [{**_route(i), "next_hop": MARKER} for i in range(count)]},
        12_000,
    ),
}


@pytest.mark.parametrize("name", list(ITEMS))
def test_a_config_with_more_items_than_a_judgment_covers_is_refused(name):
    connection_type, build, count = ITEMS[name]
    config = build(count)
    with pytest.raises(_StepBudgetSpent) as ended:
        _registry_best_match(config, CONFIG_SCHEMAS[connection_type])
    assert ended.type is _StepBudgetSpent
    with pytest.raises(ConfigValidationError) as exc:
        validate_device_config(connection_type, config, role="r1")
    _assert_not_judged(exc)


def test_a_judgment_ends_within_one_charge_of_the_budget(monkeypatch):
    """The steps spent when a judgment ends are the budget and at most one charge more,
    whatever the size of the config."""
    spent = []
    real = device_config._Judgment

    class Kept(real):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            spent.append(self)

    monkeypatch.setattr(device_config, "_Judgment", Kept)
    monkeypatch.setattr(device_config, "PUBLISHED_SCHEMA_STEP_BUDGET", 10_000)
    for count in (1_000, 4_000):
        config = {"routes": [_route(i) for i in range(count)]}
        with pytest.raises(ConfigValidationError):
            validate_device_config("Layer 3 Switch", config, role="r1")
    # The largest charge left is one route's or one text's: under 100 steps.
    assert [10_000 < judgment.spent < 10_100 for judgment in spent] == [True, True]


def test_a_config_past_the_cap_on_errors_is_refused(monkeypatch):
    config = {"interfaces": [0] * 50}
    monkeypatch.setattr(device_config, "PUBLISHED_SCHEMA_MAX_ERRORS", 50)
    with pytest.raises(ConfigValidationError) as judged:
        validate_device_config("Layer 3 Switch", config, role="r1")
    assert judged.value.reason == (
        "config failed schema validation at interfaces[49]: must be of type object"
    )
    monkeypatch.setattr(device_config, "PUBLISHED_SCHEMA_MAX_ERRORS", 49)
    with pytest.raises(ConfigValidationError) as exc:
        validate_device_config("Layer 3 Switch", config, role="r1")
    _assert_not_judged(exc)


def test_a_name_past_the_cap_on_one_match_is_refused_before_it_is_matched(monkeypatch):
    config = {"vlan_assignments": {"p" * 5_000: 10}}
    # The price is the one a published schema's match of the same pattern has.
    units = (1 + 5_000) * _published_pattern("^.+$").programsize
    price = device_config._MATCH_BASE_STEPS + units // device_config._MATCH_UNITS_PER_STEP
    monkeypatch.setattr(device_config, "PATTERN_MATCH_STEP_CAP", price)
    assert validate_device_config("Layer 2 Switch", config, role="r1") is None
    monkeypatch.setattr(device_config, "PATTERN_MATCH_STEP_CAP", price - 1)
    with pytest.raises(ConfigValidationError) as exc:
        validate_device_config("Layer 2 Switch", config, role="r1")
    _assert_not_judged(exc)


class _Clock:
    """A processor-time clock that moves `tick` seconds at each reading."""

    def __init__(self, tick: float) -> None:
        self.tick = tick
        self.reads = 0

    def __call__(self) -> float:
        self.reads += 1
        return self.reads * self.tick


def test_a_config_past_the_processor_time_ceiling_is_refused(monkeypatch):
    config = {"routes": [_route(i) for i in range(50)]}
    still = _Clock(0.0)
    monkeypatch.setattr(device_config, "_cpu_clock", still)
    assert validate_device_config("Layer 3 Switch", config, role="r1") is None
    assert still.reads > 2
    monkeypatch.setattr(device_config, "_cpu_clock", _Clock(3.0))
    with pytest.raises(ConfigValidationError) as exc:
        validate_device_config("Layer 3 Switch", config, role="r1")
    _assert_not_judged(exc)


def test_the_registry_after_a_published_schema_is_held_to_its_own_bounds():
    """A config neither schema can judge: the published schema's failure is the caller's
    to fall back from, and the registry then refuses."""
    connection_type, build, count = ITEMS["Layer 2 Switch, assignments"]
    config = build(count)
    with pytest.raises(device_config.PublishedSchemaError):
        validate_device_config_with_schema(
            connection_type, config, schema=CONFIG_SCHEMAS[connection_type], role="r1"
        )
    with pytest.raises(ConfigValidationError) as exc:
        validate_device_config_with_schema(connection_type, config, schema=None, role="r1")
    _assert_not_judged(exc)


# --- The sizes a lab has ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("connection_type", "config"),
    [
        (
            "Layer 3 Switch",
            {
                "interfaces": [_interface(i) for i in range(1_000)],
                "virtual_routers": [
                    {"name": "default", "interfaces": [f"ge-0/0/{i}" for i in range(1_000)]}
                ],
                # The most routes one reservation's pin holds (WIRE-L3-20).
                "routes": [_route(i) for i in range(1_000)],
            },
        ),
        ("Layer 2 Switch", {"vlan_assignments": {f"ge-0/0/{i}": 1 + i for i in range(4_094)}}),
    ],
    ids=["layer-3-1000-interfaces-and-routes", "layer-2-a-port-for-every-vlan"],
)
def test_a_large_switch_is_judged_well_inside_the_budget(connection_type, config):
    assert validate_device_config(connection_type, config) is None
    assert _steps(connection_type, config) * 3 < PUBLISHED_SCHEMA_STEP_BUDGET


# --- The same answers as the schema library's --------------------------------------------


def _library_reason(connection_type: str, config: dict[str, Any]) -> str | None:
    """The refusal's reason from the schema library's own validator, or None."""
    validator = jsonschema.Draft202012Validator(CONFIG_SCHEMAS[connection_type])
    error = jsonschema.exceptions.best_match(validator.iter_errors(config))
    if error is None:
        return None
    return f"config failed schema validation {schema_error_text(error, show_schema_values=True)}"


def _reason(connection_type: str, config: dict[str, Any]) -> str | None:
    try:
        validate_device_config(connection_type, config)
    except ConfigValidationError as exc:
        return exc.reason
    return None


TEXTS = ["", "eth0", "ge-0/0/1", "a" * 65, "h" * 129, "d" * 501, "\u00e9", "a\n", "a\nb", "\ud800"]
NAMES = [*TEXTS, "password", "$ref", "name", "bogus", "vlan", "interfaces", "x-y"]
VALUES = [None, True, 0, 1, 4095, 4094.0, 1.5, -1, 10**30, [], {}, [1], {"a": {"b": 1}}, *TEXTS]


def _near(config: Any, draw: random.Random) -> Any:
    """A copy of `config` with one place in it changed, added, or taken away."""
    if isinstance(config, dict):
        kept = dict(config)
        if kept and draw.random() < 0.6:
            name = draw.choice(list(kept))
            kept[name] = _near(kept[name], draw)
        elif kept and draw.random() < 0.4:
            del kept[draw.choice(list(kept))]
        else:
            kept[draw.choice(NAMES)] = draw.choice(VALUES)
        return kept
    if isinstance(config, list) and config and draw.random() < 0.8:
        at = draw.randrange(len(config))
        return [*config[:at], _near(config[at], draw), *config[at + 1 :]]
    return draw.choice(VALUES)


@pytest.mark.parametrize("connection_type", list(CONFIG_SCHEMAS))
def test_a_registry_schema_answers_as_the_library_does(connection_type):
    """The same verdict and the same text, byte for byte, for valid configs and for
    configs one to four changes away from one: the first of several errors, the schema's
    own values, and the refused fields included. The draw is seeded, so the configs are
    the same on every run."""
    draw = random.Random(1)
    reasons = set()
    for _ in range(1_500):
        config = VALID[connection_type]
        for _ in range(draw.randrange(5)):
            config = _near(config, draw)
            if not isinstance(config, dict):
                config = {"description": config}
        if not config:
            continue
        reason = _library_reason(connection_type, config)
        assert _reason(connection_type, config) == reason, ascii(config)
        reasons.add(reason)
    assert None in reasons
    assert len(reasons) > 20


def test_a_value_nested_past_the_interpreters_recursion_limit_is_refused():
    nested: Any = MARKER
    for _ in range(20_000):
        nested = [nested]
    with pytest.raises(ConfigValidationError) as exc:
        validate_device_config("Management", {"description": nested}, role="r1")
    assert exc.value.reason == (
        "config failed schema validation at description: must be of type string"
    )


# --- The registry's pattern --------------------------------------------------------------


def _patterns(schema: Any) -> set[str]:
    if isinstance(schema, list):
        return set().union(*map(_patterns, schema)) if schema else set()
    if not isinstance(schema, dict):
        return set()
    found = set(schema.get("patternProperties", {}))
    if isinstance(schema.get("pattern"), str):
        found.add(schema["pattern"])
    return found.union(*map(_patterns, schema.values()))


def test_the_registrys_patterns_are_the_ones_known_to_be_linear():
    """Python's `re` matches them, and the price of a match is no bound on a pattern
    that backtracks. `^.+$` starts at one place and reads the text once each way. A new
    pattern belongs here only once the same is known of it."""
    assert _patterns(CONFIG_SCHEMAS) == {"^.+$"}


@pytest.mark.parametrize(
    ("name", "taken"),
    [
        ("ge-0/0/1", True),
        (" ", True),
        ("\u00e9\u2028", True),
        # `$` also matches before a final newline in Python's `re`, not in RE2.
        ("uplink\n", True),
        ("uplink\n\n", False),
        ("up\nlink", False),
        ("\n", False),
        ("", False),
        # RE2 cannot read a lone surrogate at all.
        ("\ud800", True),
    ],
    ids=ascii,
)
def test_a_port_name_is_matched_as_pythons_re_matches_it(name, taken):
    reason = _reason("Layer 2 Switch", {"vlan_assignments": {name: 10}})
    if taken:
        assert reason is None
    else:
        assert reason == (
            "config failed schema validation at vlan_assignments: "
            f"does not allow the field {name!r}"
        )


@pytest.mark.parametrize("connection_type", list(CONFIG_SCHEMAS))
def test_a_registry_schema_is_within_a_published_schemas_bounds(connection_type):
    """The registry's schemas are not read as a published one is before they judge, so
    this holds them to it: within the structural bounds and unchanged by the cleaning."""
    schema = CONFIG_SCHEMAS[connection_type]
    assert _sanitize_published_schema(schema) == schema


# --- Asking for a schema without judging -------------------------------------------------


def test_a_registry_schema_is_answered_without_a_judgment(monkeypatch):
    def _forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a config was judged")

    monkeypatch.setattr(device_config, "_published_judgment", _forbidden)
    for connection_type, schema in CONFIG_SCHEMAS.items():
        assert registry_schema_for(connection_type, role="r1") is schema
    for connection_type in (None, "Layer 1 Switch"):
        with pytest.raises(ConfigValidationError) as asked:
            registry_schema_for(connection_type, role="r1")
        with pytest.raises(ConfigValidationError) as validated:
            validate_device_config(connection_type, {"vlan": 1}, role="r1")
        assert str(asked.value) == str(validated.value)


# --- On a worker thread --------------------------------------------------------------------

# How long a wait in a test may last before the test fails instead of hanging.
HANG_SECONDS = 20.0


async def _until(event: threading.Event) -> None:
    async with asyncio.timeout(HANG_SECONDS):
        while not event.is_set():
            await asyncio.sleep(0.01)


async def test_a_config_is_judged_on_a_worker_thread(monkeypatch):
    """The judgment is held at its first clock reading until this test, on the event
    loop, lets it go."""
    begun, let_go = threading.Event(), threading.Event()
    released, judged_on = [], []

    def held_clock() -> float:
        judged_on.append(threading.get_ident())
        begun.set()
        released.append(let_go.wait(HANG_SECONDS))
        return 0.0

    monkeypatch.setattr(device_config, "_cpu_clock", held_clock)
    judging = asyncio.create_task(
        judge_on_a_worker(validate_device_config, "Management", {"vlan": 0}, role="r1")
    )
    await _until(begun)
    assert not judging.done()
    let_go.set()
    with pytest.raises(ConfigValidationError) as exc:
        await judging
    assert str(exc.value) == (
        "device 'r1': config failed schema validation at vlan: must be at least 1"
    )
    assert released == [True]
    assert judged_on != [threading.get_ident()]


async def test_one_config_is_judged_at_a_time():
    running, most = 0, 0
    lock = threading.Lock()
    pause = threading.Event()

    def validate(number: int) -> None:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        pause.wait(0.005)
        with lock:
            running -= 1
        if number % 2:
            raise ConfigValidationError("device", str(number))

    results = await asyncio.gather(
        *(judge_on_a_worker(validate, number) for number in range(12)), return_exceptions=True
    )
    # Each caller has its own answer, a refusal included, and a refusal frees the turn.
    assert [None if r is None else r.reason for r in results] == [
        str(number) if number % 2 else None for number in range(12)
    ]
    assert most == 1


def test_each_event_loop_has_a_turn_of_its_own():
    """A loop that ended with judgments waiting leaves nothing a later loop meets."""

    async def two() -> None:
        await asyncio.gather(
            *(judge_on_a_worker(validate_device_config, "Management", {"vlan": 1}) for _ in "ab")
        )

    asyncio.run(two())
    asyncio.run(two())
