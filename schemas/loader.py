"""Schema loader and deterministic field security-level lookup."""

from __future__ import annotations

import copy
import json
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from schemas.db_contract import (
    DEFAULT_FALLBACK_LEVEL,
    ENTITY_TYPES,
    FIELD_MIN_LEVELS,
)

_SCHEMAS_DIR = Path(__file__).resolve().parent


@cache
def _load_schema_cached(entity_type: str) -> dict[str, Any]:
    """Load and cache the raw JSON Schema dict for a known entity type."""
    if entity_type not in ENTITY_TYPES:
        raise ValueError(
            f"Unknown entity type {entity_type!r}; expected one of {', '.join(ENTITY_TYPES)}."
        )
    schema_path = _SCHEMAS_DIR / f"{entity_type}.schema.json"
    if not schema_path.is_file():
        raise FileNotFoundError(f"Schema file not found for {entity_type!r}: {schema_path}")
    with schema_path.open("r", encoding="utf-8") as handle:
        schema: dict[str, Any] = json.load(handle)
    return schema


def get_schema(entity_type: str) -> dict[str, Any]:
    """Return a copy of the JSON Schema (Draft 2020-12) for the given entity type."""
    return copy.deepcopy(_load_schema_cached(entity_type))


@cache
def get_validator(entity_type: str) -> Draft202012Validator:
    """Return a cached Draft 2020-12 validator for the given entity type."""
    schema = _load_schema_cached(entity_type)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def get_field_min_level(entity_type: str, field_name: str) -> int:
    """Return the minimum access level (1, 2, or 3) required for a frontmatter field.

    Prefers the schema property's ``x-default-level`` annotation when defined,
    falling back to ``FIELD_MIN_LEVELS`` and finally ``DEFAULT_FALLBACK_LEVEL`` (3).
    """
    schema = _load_schema_cached(entity_type)
    properties = schema.get("properties", {})
    prop = properties.get(field_name)
    if isinstance(prop, dict) and "x-default-level" in prop:
        return int(prop["x-default-level"])
    return FIELD_MIN_LEVELS.get(field_name, DEFAULT_FALLBACK_LEVEL)
