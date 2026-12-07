"""Reading the repository's compose files, shared by the config tests that judge them.

A YAML loader that reads compose's `!override` and `!reset` tags as their plain
values, the tracked compose files, and a service's `environment` as a mapping.
"""

import re
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]


class ComposeLoader(yaml.SafeLoader):
    """Reads compose's `!override` and `!reset` tags as their plain values."""


for _tag in ("!override", "!reset"):
    ComposeLoader.add_constructor(
        _tag,
        lambda loader, node: (
            loader.construct_mapping(node, deep=True)
            if isinstance(node, yaml.MappingNode)
            else loader.construct_sequence(node, deep=True)
            if isinstance(node, yaml.SequenceNode)
            else loader.construct_scalar(node)
        ),
    )


def load_compose(name: str) -> dict:
    """The compose file at `name`, relative to the repository root, read as compose reads it."""
    return yaml.load((REPO_ROOT / name).read_text(), Loader=ComposeLoader) or {}


def tracked_compose_files() -> list[str]:
    """Every tracked compose file, by its path relative to the repository root."""
    out = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"], capture_output=True, check=True
    ).stdout.decode()
    pattern = re.compile(r"(docker-)?compose[\w.-]*\.ya?ml")
    return sorted(p for p in out.split("\0") if p and pattern.fullmatch(Path(p).name))


def service_environment(block: dict | None) -> dict:
    """A compose service's `environment`, its list form read as a mapping (a bare name
    maps to None)."""
    environment = (block or {}).get("environment") or {}
    if isinstance(environment, list):
        environment = dict(e.split("=", 1) if "=" in e else (e, None) for e in environment)
    return environment
