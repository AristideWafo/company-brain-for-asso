"""Governance metrics for pull request validation latency and rubber-stamp detection."""

from __future__ import annotations

import datetime as dt
import statistics
from collections.abc import Mapping, Sequence
from typing import Any

# PLAN.md V1 success criteria:
# - Median validation time < 3 days (72 hours)
# - Track rejection rate (if near 0%, review the validation process)
MAX_MEDIAN_VALIDATION_HOURS: float = 72.0
RUBBER_STAMP_MIN_DECIDED: int = 5
RUBBER_STAMP_REJECTION_THRESHOLD: float = 0.05


def _parse_iso_utc(value: Any) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def compute_pr_governance_metrics(prs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute PR throughput, rejection rate, validation latency, and rubber-stamp warning."""
    open_count = 0
    merged_count = 0
    rejected_count = 0
    latencies_hours: list[float] = []

    for pr in prs:
        status = str(pr.get("status") or "").strip().lower()
        if status == "open":
            open_count += 1
        elif status == "merged":
            merged_count += 1
        elif status == "rejected":
            rejected_count += 1

        if status in ("merged", "rejected"):
            created = _parse_iso_utc(pr.get("created_at"))
            decided = _parse_iso_utc(pr.get("decided_at"))
            if created is not None and decided is not None:
                delta_hours = (decided - created).total_seconds() / 3600.0
                if delta_hours >= 0.0:
                    latencies_hours.append(delta_hours)

    total_prs = len(prs)
    decided_count = merged_count + rejected_count
    rejection_rate = round(rejected_count / decided_count, 4) if decided_count > 0 else 0.0
    median_validation_hours = (
        round(float(statistics.median(latencies_hours)), 2) if latencies_hours else None
    )
    median_under_72h = (
        median_validation_hours is not None
        and median_validation_hours < MAX_MEDIAN_VALIDATION_HOURS
    )
    rubber_stamp_warning = (
        decided_count >= RUBBER_STAMP_MIN_DECIDED
        and rejection_rate < RUBBER_STAMP_REJECTION_THRESHOLD
    )

    return {
        "total_prs": total_prs,
        "open_count": open_count,
        "merged_count": merged_count,
        "rejected_count": rejected_count,
        "decided_count": decided_count,
        "rejection_rate": rejection_rate,
        "median_validation_hours": median_validation_hours,
        "median_under_72h": median_under_72h,
        "rubber_stamp_warning": rubber_stamp_warning,
    }
