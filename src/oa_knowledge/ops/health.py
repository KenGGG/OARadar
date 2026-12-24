from __future__ import annotations

from datetime import UTC, datetime


def utc_age_hours(timestamp: str, *, now: datetime | None = None) -> float:
    """Return the UTC age of a persisted timestamp in hours."""

    observed_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return (current - observed_at).total_seconds() / 3600


def last_completed_hourly_age(rows: list[dict], *, now: datetime | None = None) -> float | None:
    """Find the freshest completed hourly run with a usable, nonfuture timestamp."""
    ages = []
    for row in rows:
        if row.get("stage") != "scheduled_hourly" or row.get("status") != "completed":
            continue
        timestamp = row.get("finished_at")
        if not isinstance(timestamp, str):
            continue
        try:
            age = utc_age_hours(timestamp, now=now)
        except ValueError:
            continue
        if age >= 0:
            ages.append(age)
    return min(ages, default=None)
