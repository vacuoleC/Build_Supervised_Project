"""Versioned schemas and policy catalogs bundled with the runtime."""

from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml


def resource_root() -> Path:
    """Return the on-disk resource root for this installed package."""

    return Path(str(files(__package__)))


def load_json(relative_path: str) -> dict[str, Any]:
    """Load a JSON object from the packaged resource tree."""

    value = json.loads((resource_root() / relative_path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise TypeError(f"resource is not a JSON object: {relative_path}")
    return value


def load_yaml(relative_path: str) -> dict[str, Any]:
    """Load a YAML mapping from the packaged resource tree."""

    value = yaml.safe_load((resource_root() / relative_path).read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise TypeError(f"resource is not a YAML mapping: {relative_path}")
    return value
