"""Home Assistant services for Dreame lawn mower."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Protocol

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .coordinator import DreameLawnMowerCoordinator
from .dreame_lawn_mower_client.client import (
    REMOTE_CONTROL_MAX_ROTATION,
    REMOTE_CONTROL_MAX_VELOCITY,
)
from .dreame_lawn_mower_client.exceptions import (
    DreameLawnMowerCloudAPIError,
    DreameLawnMowerConnectionError,
    RemoteControlStateEvidenceError,
)
from .dreame_lawn_mower_client.maintenance import normalize_maintenance_item
from .dreame_lawn_mower_client.mowing_preferences import (
    MOWING_PREFERENCE_MODE_FIELD,
    normalize_mowing_preference_mode,
)
from .dreame_lawn_mower_client.schedule import (
    SCHEDULE_CHUNK_SIZE,
    decode_schedule_payload_text,
    encode_schedule_payload_text,
)
from .manual_control import remote_control_block_reason
from .runtime_data import get_coordinator

ATTR_ENTRY_ID = "entry_id"
ATTR_CHUNK_SIZE = "chunk_size"
ATTR_CONFIRM_PREFERENCE_WRITE = "confirm_preference_write"
ATTR_CONFIRM_MAINTENANCE_RESET = "confirm_maintenance_reset"
ATTR_CONFIRM_SCHEDULE_WRITE = "confirm_schedule_write"
ATTR_CUTTER_POSITION = "cutter_position"
ATTR_EDGE_CUTTING_ATTACHMENT = "edge_cutting_attachment"
ATTR_EDGE_MOWING_AUTO = "edge_mowing_auto"
ATTR_EDGE_MOWING_NUM = "edge_mowing_num"
ATTR_EDGE_MOWING_OBSTACLE_AVOIDANCE = "edge_mowing_obstacle_avoidance"
ATTR_EDGE_MOWING_SAFE = "edge_mowing_safe"
ATTR_EDGE_MOWING_WALK_MODE = "edge_mowing_walk_mode"
ATTR_ENABLED = "enabled"
ATTR_EFFICIENT_MODE = "efficient_mode"
ATTR_EXECUTE = "execute"
ATTR_AREA_ID = "area_id"
ATTR_MAP_INDEX = "map_index"
ATTR_MAINTENANCE_ITEM = "item"
ATTR_MOWING_DIRECTION_DEGREES = "mowing_direction_degrees"
ATTR_MOWING_DIRECTION_MODE = "mowing_direction_mode"
ATTR_MOWING_HEIGHT_CM = "mowing_height_cm"
ATTR_OBSTACLE_AVOIDANCE_AI_CLASSES = "obstacle_avoidance_ai_classes"
ATTR_OBSTACLE_AVOIDANCE_DISTANCE_CM = "obstacle_avoidance_distance_cm"
ATTR_OBSTACLE_AVOIDANCE_ENABLED = "obstacle_avoidance_enabled"
ATTR_OBSTACLE_AVOIDANCE_HEIGHT_CM = "obstacle_avoidance_height_cm"
ATTR_PREFERENCE_MODE = MOWING_PREFERENCE_MODE_FIELD
ATTR_PLAN_ID = "plan_id"
ATTR_PLANS = "plans"
ATTR_PROMPT = "prompt"
ATTR_ROTATION = "rotation"
ATTR_VELOCITY = "velocity"
ATTR_ZONE_ID = "zone_id"

SERVICE_PLAN_MOWING_PREFERENCE_UPDATE = "plan_mowing_preference_update"
SERVICE_PLAN_MAINTENANCE_RESET = "plan_maintenance_reset"
SERVICE_PLAN_SCHEDULE_UPLOAD = "plan_schedule_upload"
SERVICE_REMOTE_CONTROL_PREFLIGHT = "remote_control_preflight"
SERVICE_REMOTE_CONTROL_STEP = "remote_control_step"
SERVICE_REMOTE_CONTROL_STOP = "remote_control_stop"
SERVICE_SET_SCHEDULE_PLAN_ENABLED = "set_schedule_plan_enabled"
SERVICE_SET_SCHEDULE_TASK_START_TIME = "set_schedule_task_start_time"

_SERVICES_REGISTERED = "__services_registered"


def _bounded_int(*, name: str, limit: int) -> Any:
    """Return a voluptuous validator for a bounded integer control value."""

    def validator(value: Any) -> int:
        if isinstance(value, bool):
            raise vol.Invalid(f"{name} must be an integer")
        try:
            converted = int(value)
        except (TypeError, ValueError) as err:
            raise vol.Invalid(f"{name} must be an integer") from err
        if abs(converted) > limit:
            raise vol.Invalid(f"{name} must be between {-limit} and {limit}")
        return converted

    return validator


def _int_range(
    *,
    name: str,
    minimum: int | None = None,
    maximum: int | None = None,
) -> Any:
    """Return a voluptuous validator for an integer with optional bounds."""

    def validator(value: Any) -> int:
        if isinstance(value, bool):
            raise vol.Invalid(f"{name} must be an integer")
        try:
            converted = int(value)
        except (TypeError, ValueError) as err:
            raise vol.Invalid(f"{name} must be an integer") from err
        if minimum is not None and converted < minimum:
            raise vol.Invalid(f"{name} must be at least {minimum}")
        if maximum is not None and converted > maximum:
            raise vol.Invalid(f"{name} must be at most {maximum}")
        return converted

    return validator


def _preference_mode_validator(value: Any) -> int:
    """Validate a map preference mode label or integer."""
    try:
        return normalize_mowing_preference_mode(value)
    except ValueError as err:
        raise vol.Invalid(str(err)) from err


def _maintenance_item_validator(value: Any) -> str:
    """Validate a maintenance item label or alias."""
    try:
        return normalize_maintenance_item(str(value)).key
    except ValueError as err:
        raise vol.Invalid(str(err)) from err


def _schedule_plans_validator(value: Any) -> list[dict[str, Any]]:
    """Validate editable schedule plans by round-tripping the encoder."""
    if not isinstance(value, list):
        raise vol.Invalid("plans must be a list of schedule plan mappings.")
    try:
        return decode_schedule_payload_text(encode_schedule_payload_text(value))
    except Exception as err:  # noqa: BLE001 - expose readable validation text
        raise vol.Invalid(str(err)) from err


REMOTE_CONTROL_STEP_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_ROTATION): _bounded_int(
            name=ATTR_ROTATION,
            limit=REMOTE_CONTROL_MAX_ROTATION,
        ),
        vol.Required(ATTR_VELOCITY): _bounded_int(
            name=ATTR_VELOCITY,
            limit=REMOTE_CONTROL_MAX_VELOCITY,
        ),
        vol.Optional(ATTR_PROMPT, default=False): cv.boolean,
    }
)

REMOTE_CONTROL_STOP_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
    }
)

SET_SCHEDULE_PLAN_ENABLED_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_MAP_INDEX): _int_range(name=ATTR_MAP_INDEX, minimum=-1),
        vol.Required(ATTR_PLAN_ID): _int_range(name=ATTR_PLAN_ID, minimum=0),
        vol.Required(ATTR_ENABLED): cv.boolean,
        vol.Optional(ATTR_EXECUTE, default=False): cv.boolean,
        vol.Optional(ATTR_CONFIRM_SCHEDULE_WRITE, default=False): cv.boolean,
    }
)

PLAN_SCHEDULE_UPLOAD_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_MAP_INDEX): _int_range(name=ATTR_MAP_INDEX, minimum=-1),
        vol.Required(ATTR_PLANS): _schedule_plans_validator,
        vol.Optional(ATTR_CHUNK_SIZE, default=SCHEDULE_CHUNK_SIZE): _int_range(
            name=ATTR_CHUNK_SIZE,
            minimum=1,
        ),
        vol.Optional(ATTR_EXECUTE, default=False): cv.boolean,
        vol.Optional(ATTR_CONFIRM_SCHEDULE_WRITE, default=False): cv.boolean,
    }
)

SET_SCHEDULE_TASK_START_TIME_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_MAP_INDEX): _int_range(name=ATTR_MAP_INDEX, minimum=0),
        vol.Required(ATTR_PLAN_ID): _int_range(name=ATTR_PLAN_ID, minimum=0),
        vol.Required("week_day"): _int_range(name="week_day", minimum=0, maximum=6),
        vol.Optional("task_index", default=0): _int_range(
            name="task_index", minimum=0
        ),
        vol.Required("start_time"): cv.time,
        vol.Optional(ATTR_EXECUTE, default=False): cv.boolean,
        vol.Optional(ATTR_CONFIRM_SCHEDULE_WRITE, default=False): cv.boolean,
    }
)

PLAN_MAINTENANCE_RESET_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_MAINTENANCE_ITEM): _maintenance_item_validator,
        vol.Optional(ATTR_EXECUTE, default=False): cv.boolean,
        vol.Optional(ATTR_CONFIRM_MAINTENANCE_RESET, default=False): cv.boolean,
    }
)

MOWING_PREFERENCE_CHANGE_FIELDS: dict[str | vol.Marker, Any] = {
    vol.Optional(ATTR_PREFERENCE_MODE): _preference_mode_validator,
    vol.Optional(ATTR_EFFICIENT_MODE): _int_range(
        name=ATTR_EFFICIENT_MODE,
        minimum=0,
    ),
    vol.Optional(ATTR_MOWING_HEIGHT_CM): vol.Coerce(float),
    vol.Optional(ATTR_MOWING_DIRECTION_MODE): _int_range(
        name=ATTR_MOWING_DIRECTION_MODE,
        minimum=0,
        maximum=2,
    ),
    vol.Optional(ATTR_MOWING_DIRECTION_DEGREES): _int_range(
        name=ATTR_MOWING_DIRECTION_DEGREES,
        minimum=0,
        maximum=180,
    ),
    vol.Optional(ATTR_EDGE_MOWING_AUTO): cv.boolean,
    vol.Optional(ATTR_EDGE_MOWING_WALK_MODE): _int_range(
        name=ATTR_EDGE_MOWING_WALK_MODE,
        minimum=0,
        maximum=1,
    ),
    vol.Optional(ATTR_EDGE_MOWING_OBSTACLE_AVOIDANCE): cv.boolean,
    vol.Optional(ATTR_CUTTER_POSITION): _int_range(
        name=ATTR_CUTTER_POSITION,
        minimum=0,
    ),
    vol.Optional(ATTR_EDGE_MOWING_NUM): _int_range(
        name=ATTR_EDGE_MOWING_NUM,
        minimum=0,
    ),
    vol.Optional(ATTR_OBSTACLE_AVOIDANCE_ENABLED): cv.boolean,
    vol.Optional(ATTR_OBSTACLE_AVOIDANCE_HEIGHT_CM): _int_range(
        name=ATTR_OBSTACLE_AVOIDANCE_HEIGHT_CM,
        minimum=0,
    ),
    vol.Optional(ATTR_OBSTACLE_AVOIDANCE_DISTANCE_CM): _int_range(
        name=ATTR_OBSTACLE_AVOIDANCE_DISTANCE_CM,
        minimum=0,
    ),
    vol.Optional(ATTR_OBSTACLE_AVOIDANCE_AI_CLASSES): vol.All(
        cv.ensure_list,
        [vol.In(["people", "animals", "objects"])],
    ),
    vol.Optional(ATTR_EDGE_MOWING_SAFE): cv.boolean,
    vol.Optional(ATTR_EDGE_CUTTING_ATTACHMENT): cv.boolean,
}

PLAN_MOWING_PREFERENCE_UPDATE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_MAP_INDEX): _int_range(name=ATTR_MAP_INDEX, minimum=0),
        vol.Optional(ATTR_AREA_ID): _int_range(name=ATTR_AREA_ID, minimum=0),
        vol.Optional(ATTR_EXECUTE, default=False): cv.boolean,
        vol.Optional(ATTR_CONFIRM_PREFERENCE_WRITE, default=False): cv.boolean,
        **MOWING_PREFERENCE_CHANGE_FIELDS,
    }
)


@contextmanager
def _remote_control_errors() -> Iterator[None]:
    """Report known safety rejections and uncertain remote-control delivery."""
    try:
        yield
    except RemoteControlStateEvidenceError as err:
        raise ServiceValidationError(str(err)) from err
    except DreameLawnMowerConnectionError as err:
        cause = err.__cause__
        if isinstance(cause, DreameLawnMowerCloudAPIError):
            if cause.code == 80001:
                raise HomeAssistantError(
                    "Cloud timeout (80001). Remote control delivery is unconfirmed. "
                    "Check the mower in person before sending another command."
                ) from err
            raise HomeAssistantError(
                f"Remote control failed with cloud code {cause.code}."
            ) from err
        raise HomeAssistantError(
            "Remote control failed. Check the mower and its connection."
        ) from err


async def async_setup_services(hass: HomeAssistant) -> None:
    """Register domain services once."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(_SERVICES_REGISTERED):
        return

    def guard_drive(
        coordinator: DreameLawnMowerCoordinator, *, check_only: bool,
    ) -> dict[str, Any] | None:
        try:
            _guard_remote_control_step(coordinator)
        except HomeAssistantError as error:
            report = {
                "preflight": "blocked", "check_only": check_only, "reason": str(error),
                "checked_at": datetime.now(UTC).isoformat(),
                "dispatched": False, "delivery": "not_sent",
                "fault_evidence": "unknown",
            }
            coordinator.client.last_drive_check = report
            if not check_only:
                raise
            return report
        return None

    async def async_handle_remote_control_preflight(
        call: ServiceCall,
    ) -> dict[str, Any]:
        coordinator = _coordinator_from_call(hass, call)
        if (user_id := call.context.user_id) is not None:
            user = await hass.auth.async_get_user(user_id)
            entity_id = er.async_get(hass).async_get_entity_id(
                "lawn_mower", DOMAIN,
                f"{coordinator.client.descriptor.unique_id}_mower",
            )
            if (user is None or entity_id is None
                    or not user.permissions.check_entity(entity_id, POLICY_READ)):
                raise Unauthorized(context=call.context)
            if coordinator is not _coordinator_from_call(hass, call):
                raise Unauthorized(context=call.context)
        if report := guard_drive(coordinator, check_only=True):
            return report
        try:
            return await coordinator.client.async_remote_control_preflight()
        except DreameLawnMowerConnectionError as error:
            raise HomeAssistantError(str(error)) from error

    async def async_handle_remote_control_step(call: ServiceCall) -> None:
        coordinator = _coordinator_from_call(hass, call)
        guard_drive(coordinator, check_only=False)
        with _remote_control_errors():
            await coordinator.client.async_remote_control_move_step(
                rotation=call.data[ATTR_ROTATION],
                velocity=call.data[ATTR_VELOCITY],
                prompt=call.data[ATTR_PROMPT],
            )
        await coordinator.async_request_refresh()

    async def async_handle_remote_control_stop(call: ServiceCall) -> None:
        coordinator = _coordinator_from_call(hass, call)
        with _remote_control_errors():
            await coordinator.client.async_remote_control_stop()
        await coordinator.async_request_refresh()

    async def async_handle_set_schedule_plan_enabled(call: ServiceCall) -> None:
        coordinator = _coordinator_from_call(hass, call)
        _guard_schedule_write_request(call)
        if call.data[ATTR_EXECUTE]:
            result = await coordinator.async_set_schedule_plan_enabled(
                map_index=call.data[ATTR_MAP_INDEX],
                plan_id=call.data[ATTR_PLAN_ID],
                enabled=call.data[ATTR_ENABLED],
            )
            await coordinator.async_request_refresh()
        else:
            result = await coordinator.client.async_set_app_schedule_plan_enabled(
                map_index=call.data[ATTR_MAP_INDEX],
                plan_id=call.data[ATTR_PLAN_ID],
                enabled=call.data[ATTR_ENABLED],
                execute=False,
                confirm_write=False,
            )
            coordinator.last_schedule_write_result = result
            coordinator.async_update_listeners()
        _notify_schedule_plan_enabled(coordinator, result)

    async def async_handle_plan_schedule_upload(call: ServiceCall) -> None:
        coordinator = _coordinator_from_call(hass, call)
        _guard_schedule_write_request(call)
        result = await coordinator.async_plan_schedule_upload(
            map_index=call.data[ATTR_MAP_INDEX],
            plans=call.data[ATTR_PLANS],
            chunk_size=call.data[ATTR_CHUNK_SIZE],
            execute=call.data[ATTR_EXECUTE],
            confirm_write=call.data[ATTR_CONFIRM_SCHEDULE_WRITE],
        )
        if call.data[ATTR_EXECUTE]:
            await coordinator.async_request_refresh()
        _notify_schedule_plan_enabled(coordinator, result)

    async def async_handle_set_schedule_task_start_time(call: ServiceCall) -> None:
        coordinator = _coordinator_from_call(hass, call)
        _guard_schedule_write_request(call)
        start_time = call.data["start_time"]
        if start_time.second or start_time.microsecond:
            raise HomeAssistantError("Schedule start times require whole minutes.")
        result = await coordinator.async_set_schedule_task_start_time(
            map_index=call.data[ATTR_MAP_INDEX], plan_id=call.data[ATTR_PLAN_ID],
            week_day=call.data["week_day"], task_index=call.data["task_index"],
            start=start_time.hour * 60 + start_time.minute,
            execute=call.data[ATTR_EXECUTE],
            confirm_write=call.data[ATTR_CONFIRM_SCHEDULE_WRITE],
        )
        _notify_schedule_plan_enabled(coordinator, result)

    async def async_handle_plan_mowing_preference_update(
        call: ServiceCall,
    ) -> None:
        coordinator = _coordinator_from_call(hass, call)
        _guard_preference_write_request(call)
        changes = _preference_change_request(call)
        coordinator_writer = getattr(
            coordinator,
            "async_plan_mowing_preference_update",
            None,
        )
        writer = (
            coordinator_writer
            if callable(coordinator_writer)
            else coordinator.client.async_plan_app_mowing_preference_update
        )
        result = await writer(
            map_index=call.data[ATTR_MAP_INDEX],
            area_id=call.data.get(ATTR_AREA_ID),
            changes=changes,
            execute=call.data[ATTR_EXECUTE],
            confirm_write=call.data[ATTR_CONFIRM_PREFERENCE_WRITE],
        )
        if not callable(coordinator_writer):
            coordinator.last_preference_write_result = result
            coordinator.async_update_listeners()
            if call.data[ATTR_EXECUTE]:
                await coordinator.async_request_refresh()
        _notify_mowing_preference_update(coordinator, result)

    async def async_handle_plan_maintenance_reset(call: ServiceCall) -> None:
        coordinator = _coordinator_from_call(hass, call)
        _guard_maintenance_reset_request(call)
        result = await coordinator.client.async_plan_maintenance_reset(
            item=call.data[ATTR_MAINTENANCE_ITEM],
            execute=call.data[ATTR_EXECUTE],
            confirm_write=call.data[ATTR_CONFIRM_MAINTENANCE_RESET],
        )
        coordinator.last_maintenance_reset_result = result
        coordinator.async_update_listeners()
        if call.data[ATTR_EXECUTE]:
            await coordinator.async_refresh_maintenance_status(
                force=True,
                source="maintenance_reset_refresh",
            )
            await coordinator.async_request_refresh()
        _notify_maintenance_reset(coordinator, result)

    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOTE_CONTROL_PREFLIGHT,
        async_handle_remote_control_preflight,
        schema=REMOTE_CONTROL_STOP_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOTE_CONTROL_STEP,
        async_handle_remote_control_step,
        schema=REMOTE_CONTROL_STEP_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOTE_CONTROL_STOP,
        async_handle_remote_control_stop,
        schema=REMOTE_CONTROL_STOP_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_SCHEDULE_PLAN_ENABLED,
        async_handle_set_schedule_plan_enabled,
        schema=SET_SCHEDULE_PLAN_ENABLED_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAN_SCHEDULE_UPLOAD,
        async_handle_plan_schedule_upload,
        schema=PLAN_SCHEDULE_UPLOAD_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_SCHEDULE_TASK_START_TIME,
        async_handle_set_schedule_task_start_time,
        schema=SET_SCHEDULE_TASK_START_TIME_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAN_MOWING_PREFERENCE_UPDATE,
        async_handle_plan_mowing_preference_update,
        schema=PLAN_MOWING_PREFERENCE_UPDATE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAN_MAINTENANCE_RESET,
        async_handle_plan_maintenance_reset,
        schema=PLAN_MAINTENANCE_RESET_SCHEMA,
    )
    domain_data[_SERVICES_REGISTERED] = True


def _coordinator_from_call(
    hass: HomeAssistant,
    call: ServiceCall,
) -> DreameLawnMowerCoordinator:
    """Return a loaded mower owner without exposing retained cleanup runtime."""
    entry_id = call.data.get(ATTR_ENTRY_ID)
    if entry_id:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            raise ServiceValidationError(
                f"No Dreame lawn mower entry found for {entry_id}.",
                translation_domain=DOMAIN,
                translation_key="entry_not_found",
                translation_placeholders={"entry_id": entry_id},
            )
        coordinator = get_coordinator(hass, entry_id)
        if entry.state is not ConfigEntryState.LOADED or coordinator is None:
            raise ServiceValidationError(
                f"Dreame lawn mower entry {entry_id} is not loaded.",
                translation_domain=DOMAIN,
                translation_key="entry_not_loaded",
                translation_placeholders={"entry_id": entry_id},
            )
        return coordinator

    coordinators = [
        coordinator
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
        and (coordinator := get_coordinator(hass, entry.entry_id)) is not None
    ]
    if len(coordinators) == 1:
        return coordinators[0]
    if not coordinators:
        raise ServiceValidationError(
            "No Dreame lawn mower entries are loaded.",
            translation_domain=DOMAIN,
            translation_key="no_loaded_entries",
        )
    raise ServiceValidationError(
        "Multiple Dreame lawn mower entries are loaded; pass entry_id.",
        translation_domain=DOMAIN,
        translation_key="entry_id_required",
    )


def _guard_remote_control_step(coordinator: DreameLawnMowerCoordinator) -> None:
    """Block movement when the current snapshot looks unsafe for manual driving."""
    if getattr(coordinator, "connection_degraded", False):
        raise HomeAssistantError(
            "Remote control is unavailable while the mower connection is "
            "recovering. Wait for current mower state before moving it."
        )
    snapshot = coordinator.data
    if snapshot is None:
        raise HomeAssistantError("Mower state is not available yet.")

    if reason := remote_control_block_reason(snapshot):
        raise HomeAssistantError(reason)


def _guard_schedule_write_request(call: ServiceCall) -> None:
    """Block schedule writes unless the HA service confirmation gate is set."""
    if call.data[ATTR_EXECUTE] and not call.data[ATTR_CONFIRM_SCHEDULE_WRITE]:
        raise HomeAssistantError(
            "Schedule writes require confirm_schedule_write when execute is true."
        )


class _PreferenceWriteRequest(Protocol):
    @property
    def data(self) -> Mapping[str, Any]: ...


def _guard_preference_write_request(call: _PreferenceWriteRequest) -> None:
    """Block preference writes unless the HA service confirmation gate is set."""
    if call.data[ATTR_EXECUTE] and not call.data[ATTR_CONFIRM_PREFERENCE_WRITE]:
        raise HomeAssistantError(
            "Preference writes require confirm_preference_write when execute is true."
        )


def _guard_maintenance_reset_request(call: ServiceCall) -> None:
    """Block maintenance resets unless the HA service confirmation gate is set."""
    if call.data[ATTR_EXECUTE] and not call.data[ATTR_CONFIRM_MAINTENANCE_RESET]:
        raise HomeAssistantError(
            "Maintenance resets require confirm_maintenance_reset when execute is true."
        )


def _preference_change_request(call: ServiceCall) -> dict[str, Any]:
    """Return requested preference field updates from a service call."""
    return preference_change_request(call.data)


def preference_change_request(data: dict[str, Any]) -> dict[str, Any]:
    """Return requested preference field updates from parsed service data."""
    supported_fields = (
        ATTR_PREFERENCE_MODE,
        ATTR_EFFICIENT_MODE,
        ATTR_MOWING_HEIGHT_CM,
        ATTR_MOWING_DIRECTION_MODE,
        ATTR_MOWING_DIRECTION_DEGREES,
        ATTR_EDGE_MOWING_AUTO,
        ATTR_EDGE_MOWING_WALK_MODE,
        ATTR_EDGE_MOWING_OBSTACLE_AVOIDANCE,
        ATTR_CUTTER_POSITION,
        ATTR_EDGE_MOWING_NUM,
        ATTR_OBSTACLE_AVOIDANCE_ENABLED,
        ATTR_OBSTACLE_AVOIDANCE_HEIGHT_CM,
        ATTR_OBSTACLE_AVOIDANCE_DISTANCE_CM,
        ATTR_OBSTACLE_AVOIDANCE_AI_CLASSES,
        ATTR_EDGE_MOWING_SAFE,
        ATTR_EDGE_CUTTING_ATTACHMENT,
    )
    changes = {key: data[key] for key in supported_fields if key in data}
    if not changes:
        raise HomeAssistantError(
            "At least one mowing preference field must be provided for planning."
        )
    return changes


def _notify_schedule_plan_enabled(
    coordinator: DreameLawnMowerCoordinator,
    result: dict[str, Any],
) -> None:
    """Create a user-visible notification for a schedule write or dry-run."""
    title, message = _schedule_write_notification(result)
    persistent_notification.async_create(
        coordinator.hass,
        message,
        title=title,
        notification_id=(
            f"{DOMAIN}_{coordinator.entry.entry_id}_schedule_plan_enabled"
        ),
    )


def _notify_mowing_preference_update(
    coordinator: DreameLawnMowerCoordinator,
    result: dict[str, Any],
) -> None:
    """Create a user-visible notification for a preference plan or write."""
    title, message = _mowing_preference_notification(result)
    persistent_notification.async_create(
        coordinator.hass,
        message,
        title=title,
        notification_id=(
            f"{DOMAIN}_{coordinator.entry.entry_id}_plan_mowing_preference_update"
        ),
    )


def _notify_maintenance_reset(
    coordinator: DreameLawnMowerCoordinator,
    result: dict[str, Any],
) -> None:
    """Create a user-visible notification for a maintenance reset plan or write."""
    title, message = _maintenance_reset_notification(result)
    persistent_notification.async_create(
        coordinator.hass,
        message,
        title=title,
        notification_id=(
            f"{DOMAIN}_{coordinator.entry.entry_id}_plan_maintenance_reset"
        ),
    )


def _schedule_write_notification(result: dict[str, Any]) -> tuple[str, str]:
    """Return title and message for a schedule write result notification."""
    request = json.dumps(result.get("request"), sort_keys=True)
    schedule = result.get("schedule")
    target_plan = result.get("target_plan")
    target_schedule = result.get("target_schedule")
    schedule_label = (
        schedule.get("label")
        if isinstance(schedule, dict)
        else f"map {result.get('map_index')}"
    )
    plan_name = (
        target_plan.get("name")
        if isinstance(target_plan, dict) and target_plan.get("name")
        else f"plan {result.get('plan_id')}"
    )
    change_text = "will change" if result.get("changed") else "already matched"
    if result.get("executed"):
        title = "Dreame Lawn Mower Schedule Updated"
        action = "Sent"
        change_text = "changed" if result.get("changed") else "was already matched"
    else:
        title = "Dreame Lawn Mower Schedule Dry Run"
        action = "Built dry-run"

    if result.get("action") == "set_schedule_task_start_time":
        if (
            result.get("confirmed")
            and not result.get("dry_run")
            and not result.get("executed")
        ):
            title = "Dreame Lawn Mower Schedule Unchanged"
            action = "Verified unchanged"
            change_text = "was already matched"
        message = (
            f"{action} start-time edit for {schedule_label} {plan_name}: "
            f"day={result.get('week_day')}, task={result.get('task_index')}, "
            f"start={result.get('start_time')} ({change_text}). "
            f"Native readback confirmed={result.get('confirmed', False)}."
        )
    elif result.get("action") == "upload_schedule_plans":
        target_plan_count = (
            target_schedule.get("plan_count")
            if isinstance(target_schedule, dict)
            else None
        )
        target_enabled_count = (
            target_schedule.get("enabled_plan_count")
            if isinstance(target_schedule, dict)
            else None
        )
        message = (
            f"{action} schedule upload for {schedule_label}: "
            f"plans={target_plan_count}, enabled={target_enabled_count} "
            f"({change_text}), version={result.get('version')}, "
            f"payload_size={result.get('payload_size')}, "
            f"chunk_count={result.get('chunk_count')}. Request: `{request}`"
        )
    else:
        message = (
            f"{action} schedule enable request for {schedule_label} {plan_name}: "
            f"previous={result.get('previous_enabled')}, "
            f"target={result.get('enabled')} ({change_text}), "
            f"version={result.get('version')}. Request: `{request}`"
        )
    if result.get("executed") and result.get("response_data") is not None:
        response = json.dumps(result.get("response_data"), sort_keys=True)
        message = f"{message} Response: `{response}`"
    return title, message


def _maintenance_reset_notification(result: dict[str, Any]) -> tuple[str, str]:
    """Return title and message for a maintenance reset dry run or write."""
    request = json.dumps(result.get("request"), sort_keys=True)
    previous = result.get("previous_item")
    updated = result.get("updated_item")
    previous_counter = (
        previous.get("used_minutes") if isinstance(previous, dict) else None
    )
    updated_counter = updated.get("used_minutes") if isinstance(updated, dict) else None
    item_name = result.get("item_name") or result.get("item") or "maintenance item"
    if result.get("executed"):
        title = "Dreame Lawn Mower Maintenance Reset"
        action = "Sent"
        change_text = "changed" if result.get("changed") else "was already reset"
    else:
        title = "Dreame Lawn Mower Maintenance Reset Dry Run"
        action = "Built dry-run"
        change_text = "will change" if result.get("changed") else "already reset"

    message = (
        f"{action} maintenance reset for {item_name}: "
        f"counter {previous_counter} -> {updated_counter} ({change_text}). "
        f"Request: `{request}`"
    )
    if result.get("executed") and result.get("response_data") is not None:
        response = json.dumps(result.get("response_data"), sort_keys=True)
        message = f"{message} Response: `{response}`"
    return title, message


def _mowing_preference_notification(result: dict[str, Any]) -> tuple[str, str]:
    """Return title and message for a mowing-preference dry run or write."""
    request = json.dumps(result.get("request_candidate"), sort_keys=True)
    map_index = result.get("map_index")
    area_id = result.get("area_id")
    previous = result.get("previous_preference")
    updated = result.get("updated_preference")
    previous_height = (
        previous.get("mowing_height_cm") if isinstance(previous, dict) else None
    )
    updated_height = (
        updated.get("mowing_height_cm") if isinstance(updated, dict) else None
    )
    current_mode = result.get("mode_name") or result.get("mode")
    target_mode = result.get("target_mode_name") or current_mode
    changed_fields = ", ".join(result.get("changed_fields") or []) or "none"
    if result.get("executed"):
        title = "Dreame Lawn Mower Preference Updated"
        action = "Sent"
        change_text = "changed" if result.get("changed") else "was already matched"
    else:
        title = "Dreame Lawn Mower Preference Dry Run"
        action = "Built dry-run"
        change_text = "will change" if result.get("changed") else "already matched"

    scope = f"map {map_index}"
    if area_id is not None:
        scope = f"{scope} area {area_id}"

    if (
        current_mode is not None
        and target_mode is not None
        and current_mode != target_mode
    ):
        mode_text = f"mode {current_mode} -> {target_mode}"
    elif target_mode is not None:
        mode_text = f"mode={target_mode}"
    else:
        mode_text = "mode=unknown"

    details = [mode_text, f"changed_fields={changed_fields}"]
    if previous_height is not None or updated_height is not None:
        details.append(f"height {previous_height} -> {updated_height} ({change_text})")
    else:
        details.append(change_text)

    message = (
        f"{action} mowing preference update for {scope}: "
        f"{', '.join(details)}. Candidate request: `{request}`"
    )
    if result.get("executed") and result.get("response_data") is not None:
        response = json.dumps(result.get("response_data"), sort_keys=True)
        message = f"{message} Response: `{response}`"
    return title, message
