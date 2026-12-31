"""Eligibility policy for unattended starts with known, current evidence."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

from .device_code_semantics import mower_device_code_name
from .device_types import DreameMowerProperty
from .wire_values import normalize_byte_array


def fresh_fault_clear(device: Any, snapshot: Any, evidence: Mapping[str, Any]) -> bool:
    """Use only the current property batch, never a cached no-error label."""
    started = evidence.get("requested_monotonic")
    pending = getattr(device, "_native_drive_telemetry_pending", None)
    if (
        snapshot.descriptor.model != "dreame.mower.g2540d"
        or not isinstance(started, (float, int))
        or not 0 <= time.monotonic() - started <= 20
        or type(evidence.get("read_generation")) is not int
        or getattr(device, "_mqtt_generation", None) != evidence.get("read_generation")
        or (getattr(device, "_error_observed_at", None) or 0) >= started
        or (getattr(device, "_task_announcement_at", None) or 0) >= started
        or (pending is not None and pending())
    ):
        return False
    latest = getattr(device, "_heartbeat_codes", None)
    if latest is not None and latest[0] > started:
        return False
    rows = evidence.get("fault_rows")
    if not isinstance(rows, list) or len(rows) > 1:
        return False
    if rows:
        row = rows[0]
        if type(row.get("code")) is not int or row["code"] != 0:
            return False
        value = row.get("value")
        if value is not None and (type(value) is not int or value != -1):
            return False
    # A1 Pro 2000, issue #358. The app scans bytes 1..10 for device
    # codes. Require the observed idle dock shape and reject even unknown bits.
    heartbeat = evidence.get("heartbeat")
    if not isinstance(heartbeat, Mapping) or type(heartbeat.get("code")) is not int:
        return False
    raw = normalize_byte_array(heartbeat.get("value"))
    return bool(
        heartbeat["code"] == 0 and raw and len(raw) == 20
        and raw[0] == raw[-1] == 0xCE and not any(raw[1:11])
        and 20 <= raw[11] <= 100 and raw[11] == snapshot.battery_level
        and raw[12:15] == (49, 255, 0)
        and snapshot.state == "charging_completed"
    )


def scheduled_fault_clear(snapshot: Any) -> bool:
    """Keep live faults, notices and suppressed faults stronger than a clear read."""
    model = getattr(getattr(snapshot, "descriptor", None), "model", None)
    if model != "dreame.mower.g2540d":
        code = getattr(snapshot, "error_code", None)
        return (
            type(code) is int and code == 0
            and mower_device_code_name(code, model=model) == "no_device_code"
        )
    return (
        getattr(snapshot, "_scheduled_fault_read", None) is not None
        and getattr(snapshot, "state", None) != "error"
        and getattr(snapshot, "error_source", None) is None
        and not getattr(snapshot, "_error_suppression_active", False)
        and all(getattr(snapshot, key, None) in (None, -1) for key in (
            "error_code", "raw_error_code", "realtime_error_code", "status_notice_code",
        ))
    )


def scheduled_admission(
    client: Any, snapshot: Any, permission: Callable[[], bool] | None,
) -> Callable[[], bool] | None:
    """Revalidate the same A1 read after map selection and cloud login."""
    token = getattr(snapshot, "_scheduled_fault_read", None)
    if token is None:
        return permission
    device = client._device

    def admitted() -> bool:
        if permission is not None and not permission():
            return False
        if (
            device is None or client._device is not device or client._closing
            or not device._state_lock.acquire(blocking=False)
        ):
            return False
        try:
            evidence = device._fresh_task_state
            return bool(
                device._ready and device.cloud_connected
                and isinstance(evidence, Mapping)
                and token == (
                    evidence.get("read_generation"),
                    evidence.get("requested_monotonic"),
                )
                and device.data.get(DreameMowerProperty.ERROR.value) in (None, -1)
                and fresh_fault_clear(device, snapshot, evidence)
            )
        finally:
            device._state_lock.release()

    return admitted


def scheduled_start_block_reason(
    snapshot: Any,
    weather: Mapping[str, Any],
    native: Mapping[str, Any],
    *,
    minimum_battery: int = 30,
    map_index: int | None = None,
    resume_task_id: int | None = None,
) -> str | None:
    """Return a stable skip reason, retaining unknown as a distinct state."""
    if not isinstance(minimum_battery, int) or not 20 <= minimum_battery <= 100:
        raise ValueError("minimum_battery must be an integer between 20 and 100.")
    if getattr(snapshot, "online", None) is not True:
        return "connectivity_unknown_or_offline"
    if resume_task_id is None:
        if getattr(snapshot, "docked", None) is not True:
            return "not_docked"
        if getattr(snapshot, "task_resumable", None) is not False:
            return "resumable_or_unknown_task"
        if getattr(snapshot, "mowing_session_active", None) is not False:
            return "active_or_unknown_task"
    elif (
        type(resume_task_id) is not int
        or getattr(snapshot, "mission_task_id", None) != resume_task_id
        or getattr(snapshot, "paused", None) is not True
        or getattr(snapshot, "task_resumable", None) is not True
    ):
        return "owned_paused_task_unknown"
    if not scheduled_fault_clear(snapshot):
        return "fault_or_unknown_fault_state"
    if getattr(snapshot, "child_lock", None) is True:
        return "child_lock_enabled"
    battery = getattr(snapshot, "battery_level", None)
    if not isinstance(battery, (int, float)) or isinstance(battery, bool):
        return "battery_unknown"
    if not minimum_battery <= battery <= 100:
        return "battery_below_threshold_or_invalid"
    if (
        weather.get("rain_protect_end_time_present") is not True
        or weather.get("rain_protection_active") is None
        or weather.get("errors")
        or weather.get("warnings")
    ):
        return "rain_delay_unknown"
    if weather["rain_protection_active"] is not False:
        return "rain_delay_active"
    indices = native.get("map_indices")
    if native.get("map_inventory_valid") is not True or not indices:
        return "native_schedule_inventory_unknown"
    current = native.get("current_map_index")
    if current not in indices:
        return "current_map_unknown"
    if map_index is not None and map_index != current:
        return "requested_map_not_current"
    schedules = {
        entry.get("idx"): entry
        for entry in native.get("schedules", [])
        if isinstance(entry, Mapping)
    }
    required = list(indices)
    if not all(
        schedules.get(index, {}).get("protocol") == "tables" for index in indices
    ):
        required.append(-1)
    for index in required:
        entry = schedules.get(index, {})
        plans = entry.get("plans")
        if (
            entry.get("error")
            or entry.get("read_status") != "complete"
            or not isinstance(plans, list)
        ):
            return "native_schedule_state_unknown"
        if any(plan.get("enabled") is not False for plan in plans):
            return "native_schedule_enabled_or_unknown"
    return None
