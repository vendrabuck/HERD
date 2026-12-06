"""Each config-reload helper leaves the loader as the test found it (#1775).

The helpers point `herd_common.config_loader` (and, for two of them, `base_settings`)
at a test's own file by setting `HERD_CONFIG_FILE` and reloading. The loader kept the
finished test's path for the rest of the process, so a later `HerdBaseSettings`
subclass raised `ConfigFileUnusable` naming another test's file whenever the shuffled
order put it after one that left an unusable file there. Here each helper runs inside
its own `pytest.MonkeyPatch.context()` against a path that holds a directory (a file
the loader refuses), so the test does not depend on what ran before it: inside the
context the state is the poisoned one the leak left behind, and once the context
exits both modules hold exactly the objects they held before, and a Settings model
builds.
"""

import os
import re

import pytest
from herd_common import base_settings, config_loader

from tests.test_auth_settings import _settings_cls
from tests.test_base_settings import _reload_base_settings
from tests.test_config_loader import _reload_loader

# Each helper, called the way its tests call it, with the path it will point the
# loader at under `tmp_path`.
HELPERS = {
    "_reload_loader": (
        lambda mp, tmp_path: _reload_loader(mp, str(tmp_path / "config.json")),
        "config.json",
    ),
    "_reload_base_settings": (
        lambda mp, tmp_path: _reload_base_settings(mp, str(tmp_path / "config.json")),
        "config.json",
    ),
    "_settings_cls": (_settings_cls, "absent-config.json"),
}


def _namespaces() -> dict[str, dict[str, object]]:
    return {module.__name__: dict(vars(module)) for module in (config_loader, base_settings)}


def _changed(before: dict[str, dict[str, object]]) -> list[str]:
    """Every name whose object differs from `before`, or that was added or removed."""
    after = _namespaces()
    return sorted(
        f"{module}.{name}"
        for module in before
        for name in before[module].keys() | after[module].keys()
        if before[module].get(name, KeyError) is not after[module].get(name, KeyError)
    )


def _settings_with_one_field():
    class _Settings(base_settings.HerdBaseSettings):
        sibling_timeout_seconds: float = 10.0

    return _Settings()


@pytest.mark.parametrize("helper", sorted(HELPERS))
def test_a_reload_helper_leaves_the_loader_and_base_settings_as_it_found_them(helper, tmp_path):
    point_at, file_name = HELPERS[helper]
    (tmp_path / file_name).mkdir()
    unusable = str(tmp_path / file_name)
    before = _namespaces()
    env_before = os.environ.get("HERD_CONFIG_FILE")

    with pytest.MonkeyPatch.context() as mp:
        point_at(mp, tmp_path)
        # The reload happened and the loader reads this test's unusable path: the
        # state a leak would hand to the next test.
        assert config_loader.CONFIG_FILE == unusable
        assert (
            config_loader.ConfigFileUnusable
            is not before["herd_common.config_loader"]["ConfigFileUnusable"]
        )
        with pytest.raises(config_loader.ConfigFileUnusable, match=re.escape(unusable)):
            _settings_with_one_field()

    assert _changed(before) == []
    assert os.environ.get("HERD_CONFIG_FILE") == env_before
    assert config_loader.CONFIG_FILE == os.environ.get("HERD_CONFIG_FILE", "/etc/herd/config.json")
    assert _settings_with_one_field().sibling_timeout_seconds == 10.0
