"""Small helpers derived from Dreamehome app protocol assets."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Final, TypedDict

from .device_code_semantics import mower_device_code, mower_device_code_name
from .device_types import DreameMowerState
from .link_signals import decode_link_signals
from .models import DreameLawnMowerStatusBlob
from .mowing_preferences import MOWING_PREFERENCE_PROPERTY_KEY
from .wire_values import normalize_byte_array as _normalize_byte_array

MOWER_RAW_STATUS_PROPERTY_KEY: Final[str] = "1.1"
MOWER_RUNTIME_STATUS_PROPERTY_KEY: Final[str] = "1.4"
MOWER_BLUETOOTH_PROPERTY_KEY: Final[str] = "1.53"
MOWER_STATE_PROPERTY_KEY: Final[str] = "2.1"
MOWER_ERROR_PROPERTY_KEY: Final[str] = "2.2"
MOWER_TASK_PROPERTY_KEY: Final[str] = "2.50"
MOWER_TIME_PROPERTY_KEY: Final[str] = "2.51"
MOWER_BATTERY_PROPERTY_KEY: Final[str] = "3.1"
MOWER_PROPERTY_HINTS: Final[dict[str, str]] = {
    MOWER_RAW_STATUS_PROPERTY_KEY: "raw_status_blob",
    MOWER_RUNTIME_STATUS_PROPERTY_KEY: "runtime_status_blob",
    MOWER_BLUETOOTH_PROPERTY_KEY: "bluetooth_connected",
    MOWER_STATE_PROPERTY_KEY: "mower_state",
    MOWER_ERROR_PROPERTY_KEY: "mower_error",
    MOWER_TASK_PROPERTY_KEY: "task_status",
    MOWER_TIME_PROPERTY_KEY: "device_time",
    MOWING_PREFERENCE_PROPERTY_KEY: "mowing_preferences",
    MOWER_BATTERY_PROPERTY_KEY: "battery_level",
}
MOWER_STATE_LABELS: Final[dict[str, dict[str, str]]] = {
    "en": {
        "1": "Mowing",
        "2": "Standby",
        "3": "Paused",
        "4": "Paused due to errors",
        "5": "Returning Charge",
        "6": "Charging",
        "11": "Mapping",
        "13": "Charging Completed",
        "14": "Upgrading",
        "15": "Charging paused: battery temperature is too high",
        "16": "Charging paused: battery temperature is too low",
        "75": "Paused at maintenance point",
    },
    "zh": {
        "1": "割草中",
        "2": "待机中",
        "3": "暂停",
        "4": "暂停",
        "5": "正在回充",
        "6": "正在充电",
        "11": "正在建图",
        "13": "充电完成",
        "14": "正在升级",
    },
}
MOWER_STATE_KEYS: Final[dict[str, str]] = {
    "1": "mowing",
    "2": "standby",
    "3": "paused",
    "4": "paused",
    "5": "returning",
    "6": "charging",
    "11": "mapping",
    "13": "charging_completed",
    "14": "upgrading",
    "15": "charging_paused_high_temperature",
    "16": "charging_paused_low_temperature",
    "75": "paused",
}
_VIAX_500_MODELS: Final[frozenset[str]] = frozenset(
    {"mova.mower.g2583", "g2583"}
)
_VIAX_500_STATE_OVERRIDES: Final[
    dict[str, tuple[DreameMowerState, str, str]]
] = {
    "1": (DreameMowerState.MOWING, "mowing", "Mowing"),
    "2": (DreameMowerState.IDLE, "standby", "Standby"),
    "3": (DreameMowerState.PAUSED, "paused", "Paused"),
    "4": (DreameMowerState.ERROR, "error", "Paused due to errors"),
    "5": (DreameMowerState.RETURNING, "returning", "Returning to station to charge"),
    "6": (DreameMowerState.CHARGING, "charging", "Charging"),
    "11": (DreameMowerState.BUILDING, "mapping", "Mapping"),
    "13": (
        DreameMowerState.CHARGING_COMPLETED,
        "charging_completed",
        "Charging complete",
    ),
    "14": (DreameMowerState.UPGRADING, "upgrading", "Updating"),
    "15": (
        DreameMowerState.CHARGING_PAUSED_HIGH_TEMPERATURE,
        "charging_paused_high_temperature",
        "Charging paused: battery temperature is too high",
    ),
    "16": (
        DreameMowerState.CHARGING_PAUSED_LOW_TEMPERATURE,
        "charging_paused_low_temperature",
        "Charging paused: battery temperature is too low",
    ),
    "19": (
        DreameMowerState.REPOSITIONING,
        "repositioning",
        "Repositioning",
    ),
}
_VIAX_500_COLLIDING_STATE_VALUES: Final[frozenset[str]] = frozenset(
    {"15", "16", "19"}
)


def mower_property_hint(key: object) -> str | None:
    """Return the app-derived property hint for a raw siid/piid key."""
    return MOWER_PROPERTY_HINTS.get(str(key))


def mower_realtime_property_name(key: object, property_name: object = None) -> str:
    """Return a stable realtime property name, preferring known app hints."""
    key_text = str(key)
    hint = mower_property_hint(key_text)
    text = str(property_name).strip() if property_name is not None else ""
    if hint and (not text or text.startswith("UNKNOWN_REALTIME_")):
        return hint
    return text or f"UNKNOWN_REALTIME_{key_text}"


def _clean_label(value: object) -> str | None:
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    text = text.replace("_", " ").replace("wheell", "wheel")
    return text.capitalize()


def mower_state_override(
    value: object,
    *,
    model: str | None = None,
) -> DreameMowerState | None:
    """Return an exact-model normalized state for colliding raw values."""
    normalized_model = str(model or "").strip().casefold()
    if normalized_model not in _VIAX_500_MODELS:
        return None
    raw_value = str(value)
    if raw_value not in _VIAX_500_COLLIDING_STATE_VALUES:
        return None
    definition = _VIAX_500_STATE_OVERRIDES.get(raw_value)
    return definition[0] if definition is not None else None


def mower_state_label(
    value: object,
    language: str = "en",
    *,
    model: str | None = None,
) -> str | None:
    """Return the app-derived mower state label for a raw `2.1` value."""
    if value is None:
        return None

    normalized_model = str(model or "").strip().casefold()
    if normalized_model in _VIAX_500_MODELS:
        definition = _VIAX_500_STATE_OVERRIDES.get(str(value))
        if definition is not None:
            localized_label = (
                MOWER_STATE_LABELS.get(language, {}).get(str(value))
                if language != "en"
                else None
            )
            if localized_label:
                return localized_label
            return definition[2]
    label_map = MOWER_STATE_LABELS.get(language) or MOWER_STATE_LABELS["en"]
    return label_map.get(str(value))


def mower_state_key(
    value: object,
    *,
    model: str | None = None,
) -> str | None:
    """Return a stable app-derived mower state key for a raw `2.1` value."""
    if value is None:
        return None

    normalized_model = str(model or "").strip().casefold()
    if normalized_model in _VIAX_500_MODELS:
        definition = _VIAX_500_STATE_OVERRIDES.get(str(value))
        if definition is not None:
            return definition[1]
    return MOWER_STATE_KEYS.get(str(value))


def mower_error_label(
    value: object,
    *,
    model: str | None = None,
) -> str | None:
    """Return a mower-native device-code label for raw property `2.2`."""
    code = mower_device_code(value)
    if code is None:
        return None
    if code == -1:
        return "No error"
    return _clean_label(mower_device_code_name(code, model=model))


def decode_mower_task_status(value: object) -> dict[str, object] | None:
    """Return a compact structure for app task-status property `2.50`."""
    raw = value
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(raw, Mapping):
        return None

    data = raw.get("d")
    if not isinstance(data, Mapping):
        data = {}

    result: dict[str, object] = {}
    task_type = raw.get("t")
    if task_type is not None:
        result["type"] = str(task_type)
    if "exe" in data:
        result["executing"] = bool(data.get("exe"))
    if "status" in data:
        result["status"] = bool(data.get("status"))
    if "o" in data:
        result["operation"] = data.get("o")
    for source_key, result_key in (
        ("area_id", "area_ids"),
        ("region_id", "region_ids"),
    ):
        identifiers = data.get(source_key)
        if isinstance(identifiers, Sequence) and not isinstance(
            identifiers,
            str | bytes | bytearray,
        ):
            result[result_key] = [
                identifier
                for identifier in identifiers
                if isinstance(identifier, int) and not isinstance(identifier, bool)
            ]
    for source_key, result_key in (
        ("estimate_time", "estimate_time_raw"),
        ("time", "time_raw"),
    ):
        timing = data.get(source_key)
        if isinstance(timing, int | float) and not isinstance(timing, bool):
            # The firmware units and direction are not established. Preserve
            # the values for diagnostics without presenting them as duration.
            result[result_key] = timing
    return result or None


def key_definition_label(
    key_definition: Mapping[str, object] | None,
    key: object,
    value: object,
    *,
    language: str = "en",
) -> str | None:
    """Return a label from Dreame's public `keyDefine` JSON, if present."""
    if not isinstance(key_definition, Mapping) or value is None:
        return None

    definition = key_definition.get("payload")
    if not isinstance(definition, Mapping):
        definition = key_definition

    key_define = definition.get("keyDefine")
    if not isinstance(key_define, Mapping):
        return None

    key_labels = key_define.get(str(key))
    if not isinstance(key_labels, Mapping):
        return None

    language_labels = key_labels.get(language) or key_labels.get("en")
    if not isinstance(language_labels, Mapping):
        language_labels = _first_mapping_value(key_labels)
    if not isinstance(language_labels, Mapping):
        return None

    label = language_labels.get(str(value))
    return str(label).strip() if label is not None and str(label).strip() else None


def _first_mapping_value(
    value: Mapping[object, object],
) -> Mapping[object, object] | None:
    for item in value.values():
        if isinstance(item, Mapping):
            return item
    return None


_STANDARD_HEARTBEAT_LENGTH: Final[int] = 20
_MOVA_HEARTBEAT_LENGTH: Final[int] = 21
_A3_IDLE_HEARTBEAT_LENGTH: Final[int] = 22
_A3_IDLE_HEARTBEAT_MAIN_STATE_NIBBLE: Final[int] = 1
_A3_IDLE_HEARTBEAT_SUBSTATE: Final[int] = 0xFF
_A3_IDLE_HEARTBEAT_DOCKING_STATE: Final[int] = 0


def meaningful_state_update(key: str, code: object, value: object) -> bool:
    """Only accepted mower states or structurally valid heartbeats signal life."""
    if code is not None and (type(code) is not int or code != 0):
        return False
    if key == MOWER_STATE_PROPERTY_KEY:
        # Firmware can report state codes outside our display-name catalog.
        # A valid wire value proves activity, never eligibility for a command.
        if (
            isinstance(value, str) and len(value) <= 3
            and value.isascii() and value.isdigit()
        ):
            value = int(value)
        return (
            isinstance(value, int) and not isinstance(value, bool)
            and 0 < value < 255
        )
    if key != MOWER_RAW_STATUS_PROPERTY_KEY:
        return False
    raw = _normalize_byte_array(value)
    return bool(
        raw and len(raw) >= _STANDARD_HEARTBEAT_LENGTH
        and raw[0] == raw[-1] == 0xCE
    )


def _is_supported_heartbeat_frame(
    raw: Sequence[int],
    *,
    frame_valid: bool,
    property_key: str | None,
) -> bool:
    """Return whether task/docking fields are proven for this frame shape."""
    if not frame_valid:
        return False
    if len(raw) == _STANDARD_HEARTBEAT_LENGTH:
        return True
    # LiDAX Ultra 1000 captures confirm mowing outside the station and a
    # paused-to-idle station transition after the owner ends the task in the
    # app. Keep other states unclassified; never reinterpret runtime property
    # 1.4 as a heartbeat. Docking alone must not erase a resumable session.
    if len(raw) == _MOVA_HEARTBEAT_LENGTH:
        return bool(
            property_key == MOWER_RAW_STATUS_PROPERTY_KEY
            and (
                (
                    raw[12] & 0x0F == 5
                    and raw[13] == 35
                    and (raw[14] & 0x1C) >> 2 == 1
                )
                or (
                    # Observed LiDAX return after mowing, confirmed by fresh
                    # STATE 2.1 = 5. Do not accept other returning flag shapes.
                    raw[12] == 5 and raw[13] == 40 and raw[14] == 140
                )
                or (
                    raw[14] == 0
                    and (raw[12] & 0x0F, raw[13]) in {(5, 36), (1, 0xFF)}
                )
                or (
                    # LiDAX capture after charge completion: the owner
                    # confirmed no resumable task in MOVAhome. Only this
                    # observed idle form is accepted, not other flag values.
                    raw[12] & 0x0F == 1
                    and raw[13] == 0xFF
                    and raw[14] == 0x80
                )
            )
        )
    # A3 firmware appends two tail bytes to raw status property 1.1. Only its
    # observed idle-in-station fields are decoded until supervised captures
    # prove other 22-byte states. The upper nibble at index 12 carries flags
    # that vary between captures; the lower nibble carries the main state.
    # Runtime property 1.4 shares this decoder but its payload bytes must never
    # be interpreted as a heartbeat.
    return bool(
        len(raw) == _A3_IDLE_HEARTBEAT_LENGTH
        and property_key == MOWER_RAW_STATUS_PROPERTY_KEY
        and raw[12] & 0x0F == _A3_IDLE_HEARTBEAT_MAIN_STATE_NIBBLE
        and raw[13] == _A3_IDLE_HEARTBEAT_SUBSTATE
        and raw[14] == _A3_IDLE_HEARTBEAT_DOCKING_STATE
    )


def lidax_heartbeat_codes(value: object) -> frozenset[int] | None:
    """Return the device codes set in a 21-byte LiDAX heartbeat, if readable.

    Bytes 1 to 10 are a bit field: bit ``n`` of byte ``b`` is device code
    ``(b - 1) * 8 + n``. The vendor app reads current faults from it, because
    property 2.2 is pushed only when a code appears and never when it clears.
    """
    raw = _normalize_byte_array(value)
    if (
        raw is None
        or len(raw) != _MOVA_HEARTBEAT_LENGTH
        or raw[0] != 0xCE
        or raw[-1] != 0xCE
        # The purpose of this byte is unknown. Every capture has it at zero.
        or raw[19] != 0
    ):
        return None
    return frozenset(
        code
        for index, flags in enumerate(raw[1:11])
        for bit in range(8)
        if flags >> bit & 1
        and (code := index * 8 + bit) != _HEARTBEAT_UNASSIGNED_CODE
    )


def decode_mower_status_blob(
    value: object,
    *,
    source: str | None = None,
    property_key: str | None = None,
) -> DreameLawnMowerStatusBlob | None:
    """Return a conservative structure for app realtime/status byte blobs.

    The Dreamehome app exposes this as a framed byte array. We preserve indexed
    bytes for cross-device comparison and decode only the battery, charging,
    docking, and task-state fields confirmed by app logic, fixtures, and
    supervised transitions.
    """
    raw = _normalize_byte_array(value)
    if raw is None:
        return None

    frame_start = raw[0] if raw else None
    frame_end = raw[-1] if raw else None
    frame_valid = bool(len(raw) >= 2 and frame_start == 0xCE and frame_end == 0xCE)
    supported_heartbeat = _is_supported_heartbeat_frame(
        raw,
        frame_valid=frame_valid,
        property_key=property_key,
    )

    notes: list[str] = []
    if len(raw) != _STANDARD_HEARTBEAT_LENGTH and not supported_heartbeat:
        notes.append("unexpected_length")
    if not frame_valid:
        notes.append("invalid_frame_markers")

    candidate_battery_level = None
    heartbeat_charging = None
    if frame_valid and len(raw) > 11:
        raw_battery = raw[11]
        heartbeat_charging = raw_battery >= 128
        normalized_battery = raw_battery - 128 if heartbeat_charging else raw_battery
        if normalized_battery <= 100:
            candidate_battery_level = normalized_battery

    heartbeat_docking_state = None
    heartbeat_docking_state_name = None
    heartbeat_docked = None
    if supported_heartbeat:
        heartbeat_docking_state = (raw[14] & 0x1C) >> 2
        heartbeat_docking_state_name = _HEARTBEAT_DOCKING_STATES.get(
            heartbeat_docking_state
        )
        if heartbeat_docking_state_name is not None:
            heartbeat_docked = heartbeat_docking_state == 0

    task_state = _decode_heartbeat_task_state(
        raw,
        frame_valid=frame_valid,
        property_key=property_key,
    )
    notes.extend(task_state.pop("notes", ()))

    runtime_telemetry = _decode_runtime_blob_candidates(raw, frame_valid=frame_valid)
    notes.extend(runtime_telemetry.pop("notes", ()))

    signals = decode_link_signals(raw, property_key=property_key)

    return DreameLawnMowerStatusBlob(
        supported=True,
        source=source,
        raw=raw,
        length=len(raw),
        hex=bytes(raw).hex(),
        frame_start=frame_start,
        frame_end=frame_end,
        frame_valid=frame_valid,
        payload=raw[1:-1] if len(raw) >= 2 else (),
        bytes_by_index={str(index): item for index, item in enumerate(raw)},
        candidate_battery_level=candidate_battery_level,
        wifi_signal_dbm=signals.wifi_signal_dbm,
        cellular_signal_dbm=signals.cellular_signal_dbm,
        cellular_module_installed=signals.cellular_module_installed,
        cellular_plan_valid=signals.cellular_plan_valid,
        heartbeat_charging=heartbeat_charging,
        heartbeat_docking_state=heartbeat_docking_state,
        heartbeat_docking_state_name=heartbeat_docking_state_name,
        heartbeat_docked=heartbeat_docked,
        main_state=task_state.get("main_state"),
        sub_state=task_state.get("sub_state"),
        task_status=task_state.get("task_status"),
        mowing_session_active=task_state.get("mowing_session_active"),
        task_resumable=task_state.get("task_resumable"),
        candidate_runtime_region_id=runtime_telemetry.get("region_id"),
        candidate_runtime_task_id=runtime_telemetry.get("task_id"),
        candidate_runtime_progress_percent=runtime_telemetry.get("progress_percent"),
        candidate_runtime_area_progress_percent=runtime_telemetry.get(
            "area_progress_percent"
        ),
        candidate_runtime_current_area_sqm=runtime_telemetry.get("current_area_sqm"),
        candidate_runtime_total_area_sqm=runtime_telemetry.get("total_area_sqm"),
        candidate_runtime_pose_x=runtime_telemetry.get("pose_x"),
        candidate_runtime_pose_y=runtime_telemetry.get("pose_y"),
        candidate_runtime_heading_deg=runtime_telemetry.get("heading_deg"),
        candidate_runtime_track_segments=runtime_telemetry.get("track_segments", ()),
        notes=tuple(notes),
    )


# Set during normal operation and absent from every vendor fault table.
_HEARTBEAT_UNASSIGNED_CODE = 79
_HEARTBEAT_MOWING_MAIN_STATE = 4
_HEARTBEAT_DOCKING_STATES = {
    0: "in_station",
    1: "out_of_station",
    2: "docking_paused",
    3: "docking_finished",
    4: "docking_failed",
    5: "docking_in_base",
}
_HEARTBEAT_TASK_SUBSTATE_BASE = 33
_HEARTBEAT_TASK_STATUSES = {
    0: "idle",
    1: "starting",
    2: "mowing",
    3: "paused",
    4: "finished",
    5: "failed",
    6: "exit",
    7: "returning_to_dock",
}
_INACTIVE_HEARTBEAT_TASK_STATUSES = frozenset({"idle", "finished", "failed", "exit"})


class _HeartbeatTaskState(TypedDict, total=False):
    """Validated fields decoded from a supported heartbeat frame."""

    main_state: int
    sub_state: int
    task_status: str | None
    mowing_session_active: bool | None
    task_resumable: bool | None
    notes: Sequence[str]


class _RuntimeCandidates(TypedDict, total=False):
    """Optional telemetry decoded from supported runtime frame layouts."""

    pose_x: int
    pose_y: int
    heading_deg: float
    region_id: int
    task_id: int
    progress_percent: float | None
    area_progress_percent: float | None
    current_area_sqm: float
    total_area_sqm: float
    track_segments: tuple[tuple[tuple[int, int], ...], ...]
    notes: Sequence[str]


def _decode_heartbeat_task_state(
    raw: Sequence[int],
    *,
    frame_valid: bool,
    property_key: str | None,
) -> _HeartbeatTaskState:
    """Decode the active mowing session state from a supported heartbeat."""
    if not _is_supported_heartbeat_frame(
        raw,
        frame_valid=frame_valid,
        property_key=property_key,
    ):
        return {}

    main_state = (raw[12] & 0x0F) - 1
    sub_state = raw[13]
    task_status: str | None
    if main_state != _HEARTBEAT_MOWING_MAIN_STATE:
        task_status = "idle"
    else:
        task_status = _HEARTBEAT_TASK_STATUSES.get(
            sub_state - _HEARTBEAT_TASK_SUBSTATE_BASE
        )

    result: _HeartbeatTaskState = {
        "main_state": main_state,
        "sub_state": sub_state,
        "task_status": task_status,
        "mowing_session_active": (
            task_status not in _INACTIVE_HEARTBEAT_TASK_STATUSES
            if task_status is not None
            else None
        ),
        "task_resumable": task_status == "paused" if task_status is not None else None,
    }
    if task_status is None:
        result["notes"] = ("unknown_heartbeat_task_substate",)
    return result


def _decode_runtime_blob_candidates(
    raw: Sequence[int],
    *,
    frame_valid: bool,
) -> _RuntimeCandidates:
    """Return conservative pose/progress hints from runtime-status payloads."""
    result: _RuntimeCandidates = {"notes": []}
    if not frame_valid:
        return result

    pose = _decode_runtime_pose(raw)
    if pose is not None:
        result.update(pose)

    track = _decode_runtime_track_segments(raw, pose)
    if track is not None:
        result.update(track)

    task = _decode_runtime_task_block(raw)
    if task is not None:
        result.update(task)

    return result


def _decode_runtime_pose(raw: Sequence[int]) -> _RuntimeCandidates | None:
    """Decode the 6-byte overlapping 20-bit pose used in app runtime payloads."""
    if len(raw) not in (13, 22, 33, 44) or raw[0] != 0xCE:
        return None

    b0 = raw[1]
    b1 = raw[2]
    b2 = raw[3]
    b3 = raw[4]
    b4 = raw[5]
    b5 = raw[6]

    raw_x = ((b2 << 28) | (b1 << 20) | (b0 << 12)) & 0xFFFFFFFF
    if raw_x & 0x80000000:
        raw_x -= 0x100000000
    pose_x = raw_x >> 12

    raw_y = ((b4 << 24) | (b3 << 16) | (b2 << 8)) & 0xFFFFFFFF
    if raw_y & 0x80000000:
        raw_y -= 0x100000000
    pose_y = raw_y >> 12

    return {
        "pose_x": int(pose_x * 10),
        "pose_y": int(pose_y * 10),
        "heading_deg": round((b5 / 255.0) * 360.0, 1),
    }


def _decode_runtime_task_block(raw: Sequence[int]) -> _RuntimeCandidates | None:
    """Decode the 10-byte mission/progress block from framed runtime payloads."""
    if len(raw) not in (33, 44):
        return None
    if raw[0] != 0xCE or raw[-1] != 0xCE:
        return None

    offset = 22
    region_id = raw[offset]
    task_id = raw[offset + 1]
    raw_percent = raw[offset + 2] | (raw[offset + 3] << 8)
    total_area_raw = raw[offset + 4] | (raw[offset + 5] << 8) | (raw[offset + 6] << 16)
    current_area_raw = (
        raw[offset + 7] | (raw[offset + 8] << 8) | (raw[offset + 9] << 16)
    )

    total_area_sqm = round(total_area_raw / 100.0, 2) if total_area_raw else 0.0
    current_area_sqm = round(current_area_raw / 100.0, 2) if current_area_raw else 0.0

    progress_percent = None
    notes: list[str] = []
    if 0 <= raw_percent <= 10000:
        progress_percent = round(raw_percent / 100.0, 2)
    elif raw_percent:
        notes.append("unexpected_runtime_progress_value")

    area_progress_percent = None
    if total_area_sqm > 0 and 0.0 <= current_area_sqm <= total_area_sqm:
        area_progress_percent = round((current_area_sqm / total_area_sqm) * 100.0, 1)

    return {
        "region_id": region_id,
        "task_id": task_id,
        "progress_percent": progress_percent,
        "area_progress_percent": area_progress_percent,
        "current_area_sqm": current_area_sqm,
        "total_area_sqm": total_area_sqm,
        "notes": tuple(notes),
    }


def _decode_runtime_track_segments(
    raw: Sequence[int],
    pose: Mapping[str, object] | None,
) -> _RuntimeCandidates | None:
    """Decode runtime trace chunks into map-unit coordinate segments."""
    if not pose:
        return None

    base_x = pose.get("pose_x")
    base_y = pose.get("pose_y")
    if not isinstance(base_x, int) or not isinstance(base_y, int):
        return None

    chunks: list[tuple[int, int]] = []
    if len(raw) == 22 and raw[0] == 0xCE and raw[-1] == 0xCE:
        chunks.append((7, 15))
    elif len(raw) == 33 and raw[0] == 0xCE and raw[-1] == 0xCE:
        chunks.append((7, 15))
    elif len(raw) == 44 and raw[0] == 0xCE and raw[-1] == 0xCE:
        chunks.append((7, 15))
        chunks.append((32, 11))
    else:
        return None

    segments: list[tuple[tuple[int, int], ...]] = []
    for offset, length in chunks:
        segments.extend(
            _decode_runtime_track_chunk(raw, offset, length, base_x, base_y)
        )

    if not segments:
        return None
    return {"track_segments": tuple(segments)}


def _decode_runtime_track_chunk(
    raw: Sequence[int],
    offset: int,
    length: int,
    base_x: int,
    base_y: int,
) -> list[tuple[tuple[int, int], ...]]:
    """Decode one runtime trace chunk into contiguous point segments."""
    if len(raw) < offset + length or length < 7:
        return []

    segments: list[list[tuple[int, int]]] = []
    current_segment: list[tuple[int, int]] = []
    pair_count = (length - 3) // 4
    pair_offset = offset + 3

    for _ in range(pair_count):
        if pair_offset + 4 > len(raw):
            break
        dx = _signed_int16(raw[pair_offset], raw[pair_offset + 1])
        dy = _signed_int16(raw[pair_offset + 2], raw[pair_offset + 3])
        pair_offset += 4

        if abs(dx) > 32766 and abs(dy) > 32766:
            if current_segment:
                segments.append(current_segment)
                current_segment = []
            continue

        current_segment.append((base_x + dx * 10, base_y + dy * 10))

    if current_segment:
        segments.append(current_segment)

    return [tuple(segment) for segment in segments if segment]


def _signed_int16(low: int, high: int) -> int:
    value = low | (high << 8)
    if value & 0x8000:
        value -= 0x10000
    return value
