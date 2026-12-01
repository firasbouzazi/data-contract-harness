"""Project settings: ``harness.yaml`` at the root of a contracts repository.

Everything environment-specific lives here, so the harness itself has no workspace, catalog or
secret names baked in. Every key is optional; a missing file means all defaults.

    project: my-data-platform           # Asset Bundle name
    test:
      catalog: harness_test             # catalog for per-PR test schemas
      landing_volume: /Volumes/harness_test/landing/files   # synthetic test data goes here
    pii_secret_scope: harness           # secret scope holding pii_hash_key
    blocks: [blocks]                    # extra block directories (your own blocks), relative to the root
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

CONFIG_FILE = "harness.yaml"
BUILTIN_BLOCKS = Path(__file__).parent / "blocks"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_KNOWN_KEYS = {"project", "test", "pii_secret_scope", "blocks"}
_KNOWN_TEST_KEYS = {"catalog", "landing_volume"}


class ConfigError(ValueError):
    """Raised for an invalid harness.yaml."""


@dataclass(frozen=True)
class Config:
    root: Path
    project: str = "data-contract-harness"
    test_catalog: str = "harness_test"
    test_landing_volume: str = "/Volumes/harness_test/landing/files"
    pii_secret_scope: str = "harness"
    extra_block_dirs: tuple[Path, ...] = field(default_factory=tuple)

    @property
    def contracts_dir(self) -> Path:
        return self.root / "contracts"

    @property
    def plans_dir(self) -> Path:
        return self.root / "plans"

    @property
    def bundle_dir(self) -> Path:
        return self.root / "bundle"

    @property
    def block_dirs(self) -> list[Path]:
        """Built-in blocks first, then the project's own."""
        return [BUILTIN_BLOCKS, *self.extra_block_dirs]

    @property
    def landing_volume_parts(self) -> tuple[str, str, str]:
        """(catalog, schema, volume) of the landing volume, for the setup SQL."""
        catalog, schema, volume = _volume_parts(self.test_landing_volume)[:3]
        return catalog, schema, volume

    def test_source_root(self, pr_number: int | str) -> str:
        return f"{self.test_landing_volume.rstrip('/')}/pr_{pr_number}"


def _volume_parts(path: str) -> list[str]:
    parts = [p for p in path.split("/") if p]
    return parts[1:] if parts and parts[0] == "Volumes" else []


def _require_name(value: Any, key: str) -> str:
    if not isinstance(value, str) or not _NAME_RE.match(value):
        raise ConfigError(f"{CONFIG_FILE}: {key} must be a name of letters, digits, '_' or '-', got {value!r}")
    return value


def load_config(root: str | Path) -> Config:
    root = Path(root)
    path = root / CONFIG_FILE
    if not path.exists():
        return Config(root=root)
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"{CONFIG_FILE}: invalid YAML: {e}") from e
    if not isinstance(raw, dict):
        raise ConfigError(f"{CONFIG_FILE}: must be a mapping")
    unknown = set(raw) - _KNOWN_KEYS
    if unknown:
        raise ConfigError(f"{CONFIG_FILE}: unknown keys {sorted(unknown)} (known: {sorted(_KNOWN_KEYS)})")
    test = raw.get("test") or {}
    if not isinstance(test, dict) or set(test) - _KNOWN_TEST_KEYS:
        raise ConfigError(f"{CONFIG_FILE}: test may only contain {sorted(_KNOWN_TEST_KEYS)}")

    defaults = Config(root=root)
    volume = test.get("landing_volume", defaults.test_landing_volume)
    if not isinstance(volume, str) or len(_volume_parts(volume)) < 3:
        raise ConfigError(
            f"{CONFIG_FILE}: test.landing_volume must be /Volumes/<catalog>/<schema>/<volume>[/...], got {volume!r}"
        )
    blocks = raw.get("blocks") or []
    if not isinstance(blocks, list) or not all(isinstance(b, str) for b in blocks):
        raise ConfigError(f"{CONFIG_FILE}: blocks must be a list of directories")
    block_dirs = tuple(root / b for b in blocks)
    missing = [str(d) for d in block_dirs if not d.is_dir()]
    if missing:
        raise ConfigError(f"{CONFIG_FILE}: block directories not found: {missing}")

    return Config(
        root=root,
        project=_require_name(raw.get("project", defaults.project), "project"),
        test_catalog=_require_name(test.get("catalog", defaults.test_catalog), "test.catalog"),
        test_landing_volume=volume,
        pii_secret_scope=_require_name(raw.get("pii_secret_scope", defaults.pii_secret_scope), "pii_secret_scope"),
        extra_block_dirs=block_dirs,
    )
