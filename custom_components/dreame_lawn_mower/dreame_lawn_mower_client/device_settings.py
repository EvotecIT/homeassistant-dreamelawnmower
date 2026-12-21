"""Mower-native CFG device-setting codecs and write payloads."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

MINUTES_PER_DAY = 24 * 60
RAIN_DELAY_MIN_HOURS = 0
RAIN_DELAY_MAX_HOURS = 24

BATTERY_SETTING_LENGTH = 6
BATTERY_RECHARGE_LEVEL_INDEX = 0
BATTERY_RESUME_LEVEL_INDEX = 1
BATTERY_RESUME_AFTER_CHARGING_INDEX = 2
CHARGING_PERIOD_ENABLED_INDEX = 3
CHARGING_PERIOD_START_INDEX = 4
CHARGING_PERIOD_END_INDEX = 5

RAIN_SETTING_MINIMUM_LENGTH = 2
RAIN_SETTING_LENGTH = 3
RAIN_SETTING_ENABLED_INDEX = 0
RAIN_SETTING_DELAY_INDEX = 1
RAIN_SETTING_SENSITIVITY_INDEX = 2
RAIN_SETTING_DEFAULT_SENSITIVITY = 0

ANTI_THEFT_SETTING_MINIMUM_LENGTH = 3
ANTI_THEFT_LIFT_ALARM_INDEX = 0
ANTI_THEFT_OFF_MAP_ALARM_INDEX = 1
ANTI_THEFT_REAL_TIME_LOCATION_INDEX = 2
ANTI_THEFT_PIN_CHECK_INDEX = 3

DND_SETTING_LENGTH = 3
DND_ENABLED_INDEX = 0
DND_START_INDEX = 1
DND_END_INDEX = 2


def _integer(value: object) -> int:
    """Reject boolean and fractional coercion in numeric firmware fields."""
    if type(value) is int:
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdecimal():
        return int(value)
    raise ValueError("Expected an integer setting.")


def _record(value: Any, required: int) -> list[Any] | None:
    """Normalize documented fields only. Preserve unowned extension slots."""
    if isinstance(value, Mapping):
        value = value.get("value")
    if not isinstance(value, list | tuple) or len(value) < required:
        return None
    try:
        return [_integer(item) for item in value[:required]] + list(value[required:])
    except ValueError:
        return None


def _flag(value: Any) -> bool:
    return type(value) is int and value in (0, 1)


def decode_charging_settings(config: Mapping[str, Any]) -> dict[str, Any] | None:
    """Decode the six-slot BAT record without changing its threshold fields."""
    record = _record(config.get("BAT"), BATTERY_SETTING_LENGTH)
    if (
        record is None
        or not all(0 <= v <= 100 for v in record[:2])
        or not all(_flag(v) for v in record[2:4])
        or not all(0 <= v < MINUTES_PER_DAY for v in record[4:6])
    ):
        return None
    return {
        "charging_settings_available": True,
        "recharge_battery_level": record[BATTERY_RECHARGE_LEVEL_INDEX],
        "resume_battery_level": record[BATTERY_RESUME_LEVEL_INDEX],
        "resume_after_charging": bool(record[BATTERY_RESUME_AFTER_CHARGING_INDEX]),
        "charging_period_enabled": bool(record[CHARGING_PERIOD_ENABLED_INDEX]),
        "charging_period_start_minutes": record[CHARGING_PERIOD_START_INDEX],
        "charging_period_end_minutes": record[CHARGING_PERIOD_END_INDEX],
        "battery_settings_raw": record,
    }


def decode_rain_settings(config: Mapping[str, Any]) -> dict[str, Any] | None:
    """Decode WRP, filling only the sensitivity omitted by older firmware."""
    record = _record(config.get("WRP"), RAIN_SETTING_MINIMUM_LENGTH)
    if record is None or not _flag(record[0]) or not 0 <= record[1] <= 24:
        return None
    if len(record) < RAIN_SETTING_LENGTH:
        record.append(RAIN_SETTING_DEFAULT_SENSITIVITY)
    else:
        try:
            record[RAIN_SETTING_SENSITIVITY_INDEX] = _integer(
                record[RAIN_SETTING_SENSITIVITY_INDEX]
            )
        except ValueError:
            return None
    return {
        "rain_settings_available": True,
        "rain_protection_enabled": bool(record[RAIN_SETTING_ENABLED_INDEX]),
        "rain_protection_duration_hours": record[RAIN_SETTING_DELAY_INDEX],
        "rain_sensor_sensitivity": record[RAIN_SETTING_SENSITIVITY_INDEX],
        "rain_protection_raw": record,
    }


def decode_anti_theft_settings(
    config: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Decode the ATA flags reported by the mower without inventing fields."""
    record = _record(config.get("ATA"), ANTI_THEFT_SETTING_MINIMUM_LENGTH)
    if record is None or not all(_flag(v) for v in record[:3]):
        return None
    if len(record) > ANTI_THEFT_PIN_CHECK_INDEX:
        try:
            pin = _integer(record[ANTI_THEFT_PIN_CHECK_INDEX])
            if _flag(pin):
                record[ANTI_THEFT_PIN_CHECK_INDEX] = pin
        except ValueError:
            pass  # An empty optional slot does not advertise PIN control.
    supported_settings = [
        "lift_alarm_enabled",
        "off_map_alarm_enabled",
        "real_time_location_enabled",
    ]
    result: dict[str, Any] = {
        "anti_theft_settings_available": True,
        "anti_theft_settings_writable": all(
            item is None or type(item) in (str, int)
            for item in record[ANTI_THEFT_PIN_CHECK_INDEX:]
        ),
        "anti_theft_supported_settings": supported_settings,
        "lift_alarm_enabled": bool(record[ANTI_THEFT_LIFT_ALARM_INDEX]),
        "off_map_alarm_enabled": bool(record[ANTI_THEFT_OFF_MAP_ALARM_INDEX]),
        "real_time_location_enabled": bool(record[ANTI_THEFT_REAL_TIME_LOCATION_INDEX]),
        "anti_theft_settings_raw": record,
    }
    if len(record) > ANTI_THEFT_PIN_CHECK_INDEX and _flag(
        record[ANTI_THEFT_PIN_CHECK_INDEX]
    ):
        supported_settings.append("pin_check_before_power_off_enabled")
        result["pin_check_before_power_off_enabled"] = bool(
            record[ANTI_THEFT_PIN_CHECK_INDEX]
        )
    return result


def decode_do_not_disturb_settings(
    config: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Decode the DND window (enabled, start, end in minutes since midnight)."""
    record = _record(config.get("DND"), DND_SETTING_LENGTH)
    if record is None or not _flag(record[DND_ENABLED_INDEX]):
        return None
    start = record[DND_START_INDEX]
    end = record[DND_END_INDEX]
    if not (0 <= start < MINUTES_PER_DAY and 0 <= end < MINUTES_PER_DAY):
        return None
    return {
        "dnd_settings_available": True,
        "dnd_enabled": bool(record[DND_ENABLED_INDEX]),
        "dnd_start_minutes": start,
        "dnd_end_minutes": end,
        "dnd_raw": record,
    }


def decode_device_settings(config: Mapping[str, Any]) -> dict[str, Any]:
    """Decode the CFG settings this integration owns."""
    result: dict[str, Any] = {}
    charging = decode_charging_settings(config)
    if charging is not None:
        result.update(charging)
    rain = decode_rain_settings(config)
    if rain is not None:
        result.update(rain)
    anti_theft = decode_anti_theft_settings(config)
    if anti_theft is not None:
        result.update(anti_theft)
    do_not_disturb = decode_do_not_disturb_settings(config)
    if do_not_disturb is not None:
        result.update(do_not_disturb)
    if "WRF" in config:
        try:
            raw_weather = config["WRF"]
            weather = int(raw_weather) if type(raw_weather) is bool else _integer(
                raw_weather
            )
            if _flag(weather):
                result["weather_switch_enabled"] = bool(weather)
        except (TypeError, ValueError):
            pass
    return result


def validate_time_of_day(
    minutes: int, label: str, setting: str = "Charging period"
) -> int:
    """Return minutes since midnight after validating the device range."""
    try:
        normalized = _integer(minutes)
    except (TypeError, ValueError) as err:
        raise ValueError(
            f"{setting} {label} must be a number of minutes."
        ) from err
    if not 0 <= normalized < MINUTES_PER_DAY:
        raise ValueError(
            f"{setting} {label} must be between 0 and "
            f"{MINUTES_PER_DAY - 1} minutes."
        )
    return normalized


def validate_rain_delay(delay_hours: int) -> int:
    """Return a whole-hour after-rain delay supported by the mower."""
    try:
        normalized = _integer(delay_hours)
    except (TypeError, ValueError) as err:
        raise ValueError("After-rain delay must be a number of hours.") from err
    if not RAIN_DELAY_MIN_HOURS <= normalized <= RAIN_DELAY_MAX_HOURS:
        raise ValueError(
            f"After-rain delay must be between {RAIN_DELAY_MIN_HOURS} and "
            f"{RAIN_DELAY_MAX_HOURS} hours."
        )
    return normalized


def build_charging_period_request(
    *,
    enabled: bool,
    start_minutes: int,
    end_minutes: int,
) -> dict[str, Any]:
    """Build the narrow BAT charging-period setter used by the app."""
    start = validate_time_of_day(start_minutes, "start")
    end = validate_time_of_day(end_minutes, "end")
    if start == end:
        raise ValueError("Charging period start and end times must differ.")
    return {
        "m": "s",
        "t": "BAT",
        "d": {
            "type": "charging",
            "value": [int(bool(enabled)), start, end],
        },
    }


def build_do_not_disturb_request(
    *,
    enabled: bool,
    start_minutes: int,
    end_minutes: int,
) -> dict[str, Any]:
    """Build the DND setter used by the app: value plus [start, end]."""
    start = validate_time_of_day(start_minutes, "start", "Do Not Disturb")
    end = validate_time_of_day(end_minutes, "end", "Do Not Disturb")
    if start == end:
        raise ValueError("Do Not Disturb start and end times must differ.")
    return {
        "m": "s",
        "t": "DND",
        "d": {"value": int(bool(enabled)), "time": [start, end]},
    }


def build_rain_protection_request(
    *,
    enabled: bool,
    delay_hours: int,
    sensitivity: int,
) -> dict[str, Any]:
    """Build WRP while preserving the mower's existing sensitivity."""
    delay = validate_rain_delay(delay_hours)
    return {
        "m": "s",
        "t": "WRP",
        "d": {
            "value": int(bool(enabled)),
            "time": delay,
            "sen": int(sensitivity),
        },
    }


def build_anti_theft_settings_request(
    current_record: Sequence[object],
    *,
    lift_alarm_enabled: bool | None = None,
    off_map_alarm_enabled: bool | None = None,
    real_time_location_enabled: bool | None = None,
    pin_check_before_power_off_enabled: bool | None = None,
) -> dict[str, Any]:
    """Build one full ATA record while preserving unsupported future slots."""
    decoded = decode_anti_theft_settings({"ATA": current_record})
    if decoded is None:
        raise ValueError("Anti-theft settings require at least three flags.")
    record = decoded["anti_theft_settings_raw"]
    if not decoded["anti_theft_settings_writable"]:
        raise ValueError("Cannot preserve an unknown anti-theft setting.")
    changes = (
        (ANTI_THEFT_LIFT_ALARM_INDEX, lift_alarm_enabled),
        (ANTI_THEFT_OFF_MAP_ALARM_INDEX, off_map_alarm_enabled),
        (ANTI_THEFT_REAL_TIME_LOCATION_INDEX, real_time_location_enabled),
        (ANTI_THEFT_PIN_CHECK_INDEX, pin_check_before_power_off_enabled),
    )
    for index, value in changes:
        if value is None:
            continue
        if index >= len(record) or not _flag(record[index]):
            raise ValueError(
                "PIN check before power-off is not reported by this mower."
            )
        record[index] = int(bool(value))
    return {"m": "s", "t": "ATA", "d": {"value": record}}
