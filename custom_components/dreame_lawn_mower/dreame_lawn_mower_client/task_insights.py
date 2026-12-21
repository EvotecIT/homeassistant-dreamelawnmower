"""Bounded comparisons of already loaded mower history. No additional cloud reads."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any

from .task_history import TaskDetail, finite_number
from .task_observations import MAX_SAMPLE_GAP, _battery_comparison_signature


def charging_stops(samples: list[dict[str, Any]]) -> int | None:
    """Count observed transitions to charging, never battery rises or gaps."""
    count = 0
    known = False
    mowing = False
    for before, after in zip(samples, samples[1:], strict=False):
        gap = after["at"] - before["at"]
        if not after["continuous"] or not 0 < gap <= MAX_SAMPLE_GAP:
            mowing = False
            continue
        known = True
        if before["active"] and not before["charging"]:
            mowing = True
        if after["charging"] and mowing:
            count += 1
            mowing = False
    return count if known else None


def _scheduled_start(
    task: TaskDetail, battery: Mapping[str, Any], starts: Iterable[Mapping[str, Any]],
) -> str | None:
    """Only correlate a unique observed HA start with known map and target."""
    if task.started_at is None or task.mode not in (0, 2):
        return None
    index = (battery.get("settings") or {}).get("map_index")
    if type(index) is not int:
        return None
    matches = []
    for row in starts:
        if (
            row.get("status") != "started" or row.get("map_index") != index
            or row.get("targets_truncated")
            or row.get("task_type") != ("all" if task.mode == 0 else "zone")
        ):
            continue
        if task.mode == 2:
            targets = row.get("target_ids") or []
            if not targets or not all(type(v) is int for v in targets):
                continue
            if set(targets) != {z for z, _ in task.zone_results}:
                continue
        try:
            when = datetime.fromisoformat(row["observed_at"])
            if when.tzinfo and abs(when.timestamp() - task.started_at) <= 120:
                matches.append(when.isoformat())
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
    return matches[0] if len(matches) == 1 else None


def task_insights(
    task: TaskDetail, history: Iterable[TaskDetail],
    battery_for: Callable[[TaskDetail], dict[str, Any] | None],
    starts: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Compare like targets and exact photo locations on the same map revision."""
    battery = battery_for(task) or {}
    result: dict[str, Any] = {
        "charging_stops": charging_stops(battery.get("samples") or []),
        "scheduled_start": _scheduled_start(task, battery, starts),
    }
    if task.started_at is None or not task.map_revision:
        return result
    prior = sorted((
        item for item in history
        if item.id != task.id and item.map_revision == task.map_revision
        and item.started_at is not None and item.ended_at is not None
        and task.started_at - 90 * 86400 <= item.started_at < task.started_at
        and item.ended_at <= task.started_at
    ), key=lambda item: item.started_at or 0, reverse=True)[:29]
    locations = [{(x, y) for _, x, y in item.obstacle_photo_pins} for item in prior]
    result["repeated_photos"] = [
        [index, count] for index, x, y in task.obstacle_photo_pins
        if (count := sum((x, y) in points for points in locations))
    ]
    signature = _battery_comparison_signature(task)
    if signature is None:
        return result
    same = [item for item in prior if _battery_comparison_signature(item) == signature]
    if same and not task.per_zone_settings and not same[0].per_zone_settings:
        previous = same[0].recorded_settings
        result["previous_start"] = same[0].started_at
        result["changes"] = {
            key: [previous[key], value] for key, value in task.recorded_settings.items()
            if key in previous and previous[key] != value
        }
    if task.mode == 2 and len(signature[2]) == 1:
        result["zone"] = next(iter(signature[2]))
        rates = []
        for candidate in [task, *same]:
            reading = battery_for(candidate) or {}
            rate = finite_number(reading.get("percentage_points_per_sqm"))
            if reading.get("coverage") == "complete" and rate is not None:
                rates.append([candidate.started_at, round(rate * 100, 2)])
        result["zone_rates"] = rates
    return result
