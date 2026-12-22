"""Anti-leak aggregate security level propagation (`niveau = max(sources)`)."""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from schemas.db_contract import DEFAULT_FALLBACK_LEVEL

VALID_LEVELS: tuple[int, ...] = (1, 2, 3)
AggregateOperation = Literal["sum", "avg", "count", "min", "max"]
_VALID_OPERATIONS: frozenset[str] = frozenset({"sum", "avg", "count", "min", "max"})


@dataclass(frozen=True, slots=True)
class AggregateResult:
    """Computed aggregate locked to the highest security level among its sources."""

    name: str
    operation: AggregateOperation
    value: float | int
    niveau: int
    source_ids: tuple[str, ...]


def compute_aggregate_level(source_levels: Iterable[int]) -> int:
    """Return `max(source_levels)` after validating each level is 1, 2, or 3.

    If `source_levels` is empty, returns `DEFAULT_FALLBACK_LEVEL` (3) per the anti-leak rule:
    unclassified or empty aggregates default to the most restrictive level.
    """
    levels: list[int] = []
    for lvl in source_levels:
        if type(lvl) is not int or lvl not in VALID_LEVELS:
            raise ValueError(f"Invalid source security level {lvl!r}; expected 1, 2, or 3.")
        levels.append(lvl)
    if not levels:
        return DEFAULT_FALLBACK_LEVEL
    return max(levels)


def compute_typed_aggregate(
    name: str,
    operation: AggregateOperation,
    items: Sequence[tuple[str, float | int, int]],
) -> AggregateResult:
    """Compute a typed aggregate over `(source_id, numeric_value, source_level)` entries.

    Locks `result.niveau` to `compute_aggregate_level(lvl for _, _, lvl in items)`.
    """
    if operation not in _VALID_OPERATIONS:
        raise ValueError(
            f"Unsupported aggregate operation {operation!r}; "
            f"expected one of {sorted(_VALID_OPERATIONS)}."
        )

    cleaned_name = name.strip()
    if not cleaned_name:
        raise ValueError("Aggregate name must be a non-empty string.")

    source_ids: list[str] = []
    values: list[float | int] = []
    levels: list[int] = []

    for source_id, val, lvl in items:
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError(f"Invalid aggregate source_id: {source_id!r}.")
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise TypeError(
                f"Aggregate value for {source_id!r} must be int or float, got {type(val).__name__}."
            )
        if not math.isfinite(float(val)):
            raise ValueError(f"Aggregate value for {source_id!r} must be finite, got {val!r}.")
        source_ids.append(source_id.strip())
        values.append(val)
        levels.append(lvl)

    niveau = compute_aggregate_level(levels)

    if not values:
        empty_value: float | int = 0 if operation in ("sum", "count") else 0.0
        return AggregateResult(
            name=cleaned_name,
            operation=operation,
            value=empty_value,
            niveau=niveau,
            source_ids=(),
        )

    if operation == "sum":
        result_value: float | int = sum(values)
    elif operation == "avg":
        result_value = float(sum(values)) / len(values)
    elif operation == "count":
        result_value = len(values)
    elif operation == "min":
        result_value = min(values)
    else:
        result_value = max(values)

    return AggregateResult(
        name=cleaned_name,
        operation=operation,
        value=result_value,
        niveau=niveau,
        source_ids=tuple(source_ids),
    )
