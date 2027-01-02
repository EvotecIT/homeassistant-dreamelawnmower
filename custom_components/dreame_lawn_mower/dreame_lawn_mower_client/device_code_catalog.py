"""App fault identifiers for support reports. Never used for control decisions."""

from __future__ import annotations

from typing import Any, Final

from .app_model_profiles import split_mower_model

_AUDITED_BUILDS: Final = (911, 920, 926, 977, 978, 983)

# Effective identifiers across six Dreamehome builds. Keep the vendor spelling
# for matching app logs. Categories in these identifiers are not HA severities.
_COMMON: Final = {
    0: "FAULT_HANGING",
    1: "FAULT_TILTED",
    2: "FAULT_TRAPPED",
    3: "FAULT_NARROW_PATH_TO_STATION",
    4: "FAULT_LEFT_WHEEL",
    5: "FAULT_RIGHT_WHEEL",
    6: "FAULT_LIFT_MOTOR",
    7: "FAULT_CUTTER",
    8: "FAULT_SIDED_MOTOR",
    9: "FAULT_CRASH_PLATE",
    10: "FAULT_CHARGING",
    11: "FAULT_BATTERY_OVERHEAT",
    12: "FAULT_LIDAR_COVERED",
    13: "FAULT_LIDAR_OVERHEAT_WITHOUT_MAP",
    14: "FAULT_LIDAR_OVERHEAT_WITH_MAP",
    15: "FAULT_LIDAR_OVERHEAT",
    16: "INFO_DARK_SCHEDULE_SUSPEND",
    17: "FAULT_LIDAR_ABNORMAL",
    18: "FAULT_LOCATION_WEAK",
    19: "FAULT_LOCATION_LOST",
    20: "FAULT_SENSOR",
    21: "FAULT_IN_FORBIDDEN_AREA",
    22: "FAULT_OUT_OF_MAP",
    23: "FAULT_EMERGENCY_STOP",
    24: "FAULT_BATTERY_LOW",
    25: "FAULT_ROBOT_BOOT_ABNORMAL",
    26: "FAULT_AWAY_FROM_MAP",
    27: "FAULT_HUMAN_DETECTED",
    28: "FAULT_BLADE_LOSS",
    29: "FAULT_STATION_LOSS",
    30: "FAULT_MAINTAIN_LOSS",
    31: "ALERT_BACK_CHARGE_FAILED",
    32: "ALERT_DOCKING_FAILED",
    33: "ALERT_LOCATING_FAILED_WITH_MAP",
    34: "ALERT_LOCATING_FAILED_WITHOUT_MAP",
    35: "ALERT_LOCATING_ABNORMAL",
    36: "ALERT_TASK_START_FAILED",
    37: "FAULT_PATH_IMPASSABLE",
    38: "ALERT_LIDAR_DIRTY",
    39: "ALERT_CAM_DIRTY",
    40: "ALERT_CAM_ABNORMAL",
    41: "ALERT_CAM_COVER",
    42: "ALERT_BATTERY_OVERHEAT",
    43: "ALERT_BATTERY_TEMP_LOW",
    44: "ALERT_AUTOBUILD_STOP",
    45: "ALERT_AUTOBUILD_SIDE",
    46: "INFO_BORDER_FINISH",
    47: "INFO_NEW_MAP",
    48: "INFO_TASK_FINISH",
    49: "INFO_DESTINATION_NOT_REACHABLE",
    50: "INFO_TASK_START",
    51: "INFO_CRUISE_START",
    52: "INFO_POINT_AND_GO_START",
    53: "INFO_SCHEDULE_START",
    54: "INFO_BATTERY_LOW_RETURNING",
    55: "INFO_BATTERY_LOW_SCHEDULE_SUSPEND",
    56: "INFO_BAD_WEATHER_PROTECTING",
    57: "INFO_RAIN_SCHEDULE_INTERUPTED",
    58: "INFO_RAIN_SCHEDULE_SUSPEND",
    59: "FAULT_BATTERY_TEMP_LOW",
    60: "INFO_FROZEN_SCHEDULE_SUSPEND",
    61: "INFO_NOT_DISTURB_RETURNING",
    62: "INFO_NOT_DISTURB_SCHEDULE_SUSPEND",
    63: "INFO_WORKING_SCHEDULE_SUSPEND",
    64: "INFO_REMOTE_CONTROLING_SCHEDULE_SUSPEND",
    65: "INFO_EMERGENCY_STOPPED_SCHEDULE_SUSPEND",
    66: "INFO_TOP_COVER_OPEN_SCHEDULE_SUSPEND",
    67: "INFO_FAULT_MODE_SCHEDULE_SUSPEND",
    68: "INFO_SCHEDULE_TIMEOUT",
    69: "INFO_STATION_NOT_CONNECTED_TO_WORKING_AREA",
    70: "INFO_CONTINUE_FROM_BREAKPOINT",
    71: "INFO_IDLE_TIMEOUT_RETURNING",
    72: "INFO_PAUSE_TIMEOUT_RETURNING",
    73: "FAULT_TOP_COVER_OPEN",
    74: "FAULT_CRUISE_TASK_FINISH",
    75: "FAULT_GO_TO_CLEANPOINT_SUCCESS",
    76: "FAULT_GO_TO_CLEANPOINT_FAILED",
    77: "FAULT_EXCEPTION_ON_WAY_TO_CLEANPOINT",
    80: "INFO_LIDAR_COOLING",
}
_A1: Final = {"p2255", "g2422"}
_OVERRIDES: Final = {
    "g2541": {
        19: "FAULT_LEFT_FRONT_WHEEL",
        45: "FAULT_RIGHT_FRONT_WHEEL",
        46: "FAULT_RIGHT_CUTTER",
    },
    "q2501": {
        19: "FAULT_LEFT_FRONT_WHEEL",
        39: "FAULT_EDGE_BLADE_LOSS",
        45: "FAULT_RIGHT_FRONT_WHEEL",
        47: "FAULT_EDGE_CUTTER",
    },
    "g2566": {
        74: "INFO_CRUISE_TASK_FINISH",
        78: "INFO_LIGHT_LOW_BACK_CHARGING",
    },
}
# Codes reached only through the legacy fallback in build 983.
_A1_LEGACY: Final = {8, 18, 19, 27, 34, 35, 39, 40, 41, 44, 45, 46, 47, 51, 52}
_A2_LEGACY: Final = {18, 19, 34, 39, 45, 46, 47, 52}
_LEGACY: Final = {
    "g2408": _A2_LEGACY,
    "g2568": _A2_LEGACY,
    "p2255": _A1_LEGACY,
    "g2422": _A1_LEGACY,
    "g2541": {18, 29, 34, 39, 47, 52},
    "q2501": {18, 29, 34, 46, 52},
    "g2566": {6, 8, 9, 12, 13, 14, 15, 19, 34, 38, 39, 45, 46, 47, 51, 52, 66, 73},
}
_IOT_ONLY: Final = {
    44, 50, 51, *range(53, 59), *range(60, 69), 70, 71, 72, 75, 76, 77, 78,
}


def fault_catalog(model: str | None) -> str | None:
    """Only explicit family selections count. Never borrow the app default."""
    parsed = split_mower_model(model)
    if not parsed or parsed[0] == "mova":
        return None
    family = parsed[1]
    if family == "g2540":
        return "g2422"
    return family if family in _LEGACY else None


def app_code_evidence(code: int, model: str | None) -> list[dict[str, Any]]:
    """Describe observed tables by plugin build, independent of device firmware."""
    # MOVAhome evidence recorded in #267 for this exact LiDAX Ultra 1000.
    # No plugin build or channel breakdown was recorded for those identifiers.
    if split_mower_model(model) == ("mova", "g2529", "c") and 74 <= code <= 77:
        return [{"builds": [], "symbol": _COMMON[code], "tables": []}]
    catalog = fault_catalog(model)
    if catalog is None or (catalog in _A1 and code == 74):
        return []
    symbol = _OVERRIDES.get(catalog, {}).get(code, _COMMON.get(code))
    if not symbol:
        return []
    if catalog in _A1 and code == 44:
        symbol = "ALERT_AUTOBUILD_BORDER"
    if code in _LEGACY[catalog]:
        tables = ["legacy"]
    elif code in _IOT_ONLY:
        tables = ["iot"]
    else:
        tables = ["iot", "heartbeat"]
    builds = list(_AUDITED_BUILDS)
    if code == 25:
        return [
            {"builds": builds[:-1], "symbol": "FAULT_MAP_FILE_CRACK",
             "tables": ["legacy"]},
            {"builds": [983], "symbol": symbol, "tables": tables},
        ]
    if code == 80:
        builds = [977, 978, 983]
    return [{"builds": builds, "symbol": symbol, "tables": tables}]
