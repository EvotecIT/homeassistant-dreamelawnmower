"""Lawn mower platform for Dreame lawn mower."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from time import time
from types import SimpleNamespace
from typing import Any, cast

import voluptuous as vol
from homeassistant.components.lawn_mower import LawnMowerEntity
from homeassistant.components.lawn_mower.const import (
    LawnMowerActivity,
    LawnMowerEntityFeature,
)
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import (
    AddEntitiesCallback,
    async_get_current_platform,
)
from homeassistant.util import dt as dt_util

from .const import (
    ACTIVITY_DOCKED,
    ACTIVITY_ERROR,
    ACTIVITY_IDLE,
    ACTIVITY_MOWING,
    ACTIVITY_PAUSED,
    ACTIVITY_RETURNING,
)
from .control_options import (
    MOWING_ACTION_EDGE,
    MOWING_ACTION_SPOT,
    MOWING_ACTION_ZONE,
    active_map_index,
    contour_label,
    current_contour_entries,
    current_map_index,
    current_spot_entries,
    current_zone_entries,
    map_entries,
    mowing_action_label,
)
from .coordinator import DreameLawnMowerCoordinator
from .dreame_lawn_mower_client import DreameLawnMowerConnectionError
from .dreame_lawn_mower_client.app_map_metadata import (
    current_app_map_patrol_point_ids,
    current_app_map_patrol_point_ids_in_zones,
)
from .dreame_lawn_mower_client.device_code_semantics import mower_device_code
from .dreame_lawn_mower_client.feature_capabilities import (
    resolved_feature_capabilities,
)
from .dreame_lawn_mower_client.mowing_preferences import (
    normalize_mowing_preference_mode,
)
from .entity import DreameLawnMowerEntity
from .georeference import (
    Georeference,
    current_georeference_map_index,
    register_georeference_services,
    store_georeference,
)
from .managed_mowing import ManagedMowing
from .managed_mowing_state import MANAGED_FIELDS
from .mowing_automation import automation_runtime
from .mowing_command import (
    async_run_mowing_command as _async_run_targeted_mowing_command,
)
from .mowing_command import cancel_managed_mowing, scheduled_control_fields
from .mowing_preference_control import async_update_selected_mowing_preference
from .runtime_cache import (
    begin_runtime_mission_session,
    runtime_mission_session_generation,
)
from .runtime_data import DreameLawnMowerConfigEntry
from .scheduled_mowing import _publish, async_start_scheduled_mowing
from .services import (
    ATTR_CONFIRM_PREFERENCE_WRITE,
    ATTR_EXECUTE,
    ATTR_PREFERENCE_MODE,
    ATTR_ZONE_ID,
    MOWING_PREFERENCE_CHANGE_FIELDS,
    _guard_preference_write_request,
    preference_change_request,
)
from .session_timing import observed_mowing_time_attributes
from .task_history_api import task_history_api_path

# Vendor fault table: 27 FAULT_HUMAN_DETECTED.
HUMAN_DETECTED_CODE = 27

# Command owners serialize writes; scheduled rejection and stop requests must
# reach those owners without waiting behind another entity service.
PARALLEL_UPDATES = 0

ACTIVITY_MAP = {
    ACTIVITY_DOCKED: LawnMowerActivity.DOCKED,
    ACTIVITY_ERROR: LawnMowerActivity.ERROR,
    ACTIVITY_IDLE: LawnMowerActivity.DOCKED,
    ACTIVITY_MOWING: LawnMowerActivity.MOWING,
    ACTIVITY_PAUSED: LawnMowerActivity.PAUSED,
    ACTIVITY_RETURNING: LawnMowerActivity.RETURNING,
}


def _normalize_contour_ids(contour_ids: Any) -> list[list[int]]:
    """Validate and normalize contour ids to integer pairs."""
    if not isinstance(contour_ids, list) or not contour_ids:
        raise HomeAssistantError("At least one contour id pair is required.")

    normalized: list[list[int]] = []
    for contour_id in contour_ids:
        if not isinstance(contour_id, (list, tuple)) or len(contour_id) != 2:
            raise HomeAssistantError(
                "Each contour id must be a two-item list such as [1, 0]."
            )

        pair: list[int] = []
        for value in contour_id:
            if isinstance(value, bool):
                raise HomeAssistantError("Contour id values must be integers.")
            try:
                pair.append(int(value))
            except (TypeError, ValueError) as err:
                raise HomeAssistantError("Contour id values must be integers.") from err
        normalized.append(pair)

    return normalized


def _validate_contour_ids(contour_ids: Any) -> list[list[int]]:
    """Wrap contour-id validation for voluptuous entity-service schemas."""
    try:
        return _normalize_contour_ids(contour_ids)
    except HomeAssistantError as err:
        raise vol.Invalid(str(err)) from err


def latest_person_detection(events: list[dict[str, Any]]) -> datetime | None:
    """Return when the newest retained human-detection notice was observed."""
    for event in events:
        if mower_device_code(event.get("code")) == HUMAN_DETECTED_CODE:
            observed = event.get("observed_at")
            if not isinstance(observed, str):
                return None
            return dt_util.parse_datetime(observed)
    return None


def _validate_preference_mode(preference_mode: Any) -> int:
    """Validate a map preference mode label or integer."""
    try:
        return normalize_mowing_preference_mode(preference_mode)
    except ValueError as err:
        raise vol.Invalid(str(err)) from err


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DreameLawnMowerConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the mower entity."""
    coordinator: DreameLawnMowerCoordinator = entry.runtime_data
    platform = async_get_current_platform()
    platform.async_register_entity_service(
        "start_scheduled_mowing",
        {
            vol.Optional("task_type", default="all"): vol.In(
                ["all", "zone", "edge", "spot"],
            ),
            vol.Optional("minimum_battery", default=30): vol.All(
                vol.Coerce(int),
                vol.Range(min=20, max=100),
            ),
            vol.Optional("map_index"): vol.All(vol.Coerce(int), vol.Range(min=0)),
            vol.Optional("zone_ids"): [vol.All(vol.Coerce(int), vol.Range(min=0))],
            vol.Optional("spot_ids"): [vol.All(vol.Coerce(int), vol.Range(min=0))],
            vol.Optional("contour_ids"): vol.Any([], _validate_contour_ids),
            **MANAGED_FIELDS,
        },
        "async_start_scheduled_mowing",
        supports_response=SupportsResponse.OPTIONAL,
    )
    platform.async_register_entity_service(
        "cancel_scheduled_mowing", {}, "async_cancel_scheduled_mowing",
    )
    platform.async_register_entity_service(
        "set_rotation_zone_rest_days",
        {
            vol.Optional("map_index"): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=65535)
            ),
            vol.Required("zone_id"): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=65535)
            ),
            vol.Optional("rest_days"): vol.Any(
                None, vol.All(vol.Coerce(int), vol.Range(min=0, max=30))
            ),
        },
        "async_set_rotation_zone_rest_days",
    )
    platform.async_register_entity_service(
        "start_zone_mowing",
        {vol.Required("zone_ids"): [vol.Coerce(int)]},
        "async_start_zone_mowing",
    )
    platform.async_register_entity_service(
        "start_spot_mowing",
        {vol.Required("spot_ids"): [vol.Coerce(int)]},
        "async_start_spot_mowing",
    )
    platform.async_register_entity_service(
        "start_edge_mowing",
        {vol.Required("contour_ids"): _validate_contour_ids},
        "async_start_edge_mowing",
    )
    platform.async_register_entity_service(
        "start_point_patrol",
        {
            vol.Exclusive("point_ids", "patrol_points"): [
                vol.All(vol.Coerce(int), vol.Range(min=1)),
            ],
            vol.Exclusive("zone_ids", "patrol_points"): [
                vol.All(vol.Coerce(int), vol.Range(min=1)),
            ],
        },
        "async_start_point_patrol",
    )
    platform.async_register_entity_service(
        "start_edge_patrol",
        {vol.Optional("contour_ids"): _validate_contour_ids},
        "async_start_edge_patrol",
    )
    platform.async_register_entity_service(
        "download_session_photos",
        {
            vol.Optional("session_count", default=1): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=20),
            ),
        },
        "async_download_session_photos",
        supports_response=SupportsResponse.OPTIONAL,
    )
    platform.async_register_entity_service(
        "download_person_photo",
        {vol.Optional("detected_at"): cv.datetime},
        "async_download_person_photo",
        supports_response=SupportsResponse.OPTIONAL,
    )
    platform.async_register_entity_service(
        "switch_current_map",
        {vol.Required("map_index"): vol.Coerce(int)},
        "async_switch_current_map",
    )
    platform.async_register_entity_service(
        "cancel_current_task",
        {},
        "async_cancel_current_task",
    )
    platform.async_register_entity_service(
        "plan_map_preference_mode_update",
        {
            vol.Required(ATTR_PREFERENCE_MODE): _validate_preference_mode,
            vol.Optional(ATTR_EXECUTE, default=False): cv.boolean,
            vol.Optional(ATTR_CONFIRM_PREFERENCE_WRITE, default=False): cv.boolean,
        },
        "async_plan_map_preference_mode_update",
    )
    platform.async_register_entity_service(
        "plan_zone_mowing_preference_update",
        {
            vol.Optional(ATTR_ZONE_ID): vol.Coerce(int),
            vol.Optional(ATTR_EXECUTE, default=False): cv.boolean,
            vol.Optional(ATTR_CONFIRM_PREFERENCE_WRITE, default=False): cv.boolean,
            **MOWING_PREFERENCE_CHANGE_FIELDS,
        },
        "async_plan_zone_mowing_preference_update",
    )
    register_georeference_services(platform)
    async_add_entities([DreameLawnMower(coordinator)])


class DreameLawnMower(DreameLawnMowerEntity, LawnMowerEntity):
    """Main mower entity."""

    _unrecorded_attributes = frozenset(
        {
            # Change on nearly every refresh; recording them stores a new copy
            # of the whole (large) attribute set each time.
            "connection_last_success_at",
            "mowed_area",
            "mowing_time",
            "cleaned_area",
            "cleaning_time",
            "observed_mowing_time",
            "observed_mowing_time_details",
            "recent_scheduled_runs",
            "cloud_update_time",
            "current_vector_map_mow_path_point_count",
            "capabilities",
            "feature_capabilities",
            "selected_map_preference",
            "selected_zone_preference",
            "available_map_indices",
            "available_map_labels",
            "available_contour_ids",
            "available_contour_labels",
            "available_zone_ids",
            "available_spot_ids",
            "available_vector_map_names",
        }
    )

    _attr_supported_features = (
        LawnMowerEntityFeature.START_MOWING
        | LawnMowerEntityFeature.PAUSE
        | LawnMowerEntityFeature.DOCK
    )
    _attr_name = None

    def __init__(self, coordinator: DreameLawnMowerCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._descriptor.unique_id}_mower"
        self._session_photo_lock = asyncio.Lock()
        self._managed_mowing: ManagedMowing | None = None

    async def async_added_to_hass(self) -> None:
        """Attach optional automation state to the mower's runtime lifetime."""
        await super().async_added_to_hass()
        self._managed_mowing = ManagedMowing(self)
        self.coordinator.managed_mowing = self._managed_mowing
        try:
            await self._managed_mowing.async_start()
        except Exception:
            logging.getLogger(__name__).exception("Managed mowing storage unavailable")
            await self._managed_mowing.async_close()
            self._managed_mowing = None
            self.coordinator.managed_mowing = None
        runtime = automation_runtime(self.coordinator)
        if runtime is not None:
            runtime.bind("mower", self)

    async def async_will_remove_from_hass(self) -> None:
        """Drain managed automation before the mower entity is removed."""
        runtime = getattr(self.coordinator, "mowing_automation", None)
        if runtime is not None:
            await runtime.async_close()
        if self._managed_mowing:
            await self._managed_mowing.async_close()
        await super().async_will_remove_from_hass()

    @property
    def activity(self) -> LawnMowerActivity | None:
        """Return the current mower activity."""
        if self.coordinator.data is None:
            return None
        return ACTIVITY_MAP.get(
            self.coordinator.data.activity,
            LawnMowerActivity.DOCKED,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional mower attributes."""
        snapshot = self.coordinator.data
        capability_evidence = getattr(
            self.coordinator,
            "feature_capability_evidence",
            None,
        )
        observed_features, advertised_features = (
            capability_evidence()
            if capability_evidence is not None
            else (frozenset(), frozenset())
        )
        device = getattr(self.coordinator.client, "device", None)
        vector_map_details = (
            self.coordinator.vector_map_details
            if isinstance(self.coordinator.vector_map_details, dict)
            else None
        )
        zone_entries = current_zone_entries(
            self.coordinator.batch_device_data,
            self.coordinator.app_maps,
            getattr(self.coordinator, "vector_map_details", None),
            selected_map_index=self.coordinator.selected_map_index,
        )
        contour_entries = current_contour_entries(
            self.coordinator.vector_map_details,
            self.coordinator.app_maps,
            self.coordinator.batch_device_data,
            selected_map_index=self.coordinator.selected_map_index,
        )
        spot_entries = current_spot_entries(
            self.coordinator.app_maps,
            self.coordinator.batch_device_data,
            selected_map_index=self.coordinator.selected_map_index,
        )
        maps = map_entries(
            self.coordinator.app_maps,
            self.coordinator.batch_device_data,
        )
        selected_map_index = self._selected_map_index(maps)
        active_app_map_index = (
            self.coordinator.app_maps.get("current_map_index")
            if isinstance(self.coordinator.app_maps, dict)
            else None
        )
        current_vector_map = self._current_vector_map_entry(
            vector_map_details,
            active_app_map_index,
        )
        current_zone_preference = self._selected_zone_preference(
            selected_map_index,
            zone_entries,
        )
        current_map_preference = self._selected_map_preference(
            selected_map_index,
            maps,
        )
        available_vector_map_names = self._available_vector_map_names(
            vector_map_details
        )
        connection_last_success_at = getattr(
            self.coordinator, "connection_last_success_at", None
        )
        connection_degraded_since = getattr(
            self.coordinator, "connection_degraded_since", None
        )
        connection_recovered_at = getattr(
            self.coordinator, "connection_recovered_at", None
        )
        return {
            "connection_degraded": getattr(
                self.coordinator,
                "connection_degraded",
                False,
            ),
            "connection_failure_count": (
                getattr(self.coordinator, "connection_failure_count", 0)
            ),
            "mower_dashboard_schema": 1,
            "task_history_api_path": task_history_api_path(
                self.coordinator.entry.entry_id
            ),
            "connection_last_success_at": (
                connection_last_success_at.isoformat()
                if connection_last_success_at is not None
                else None
            ),
            "connection_degraded_since": (
                connection_degraded_since.isoformat()
                if connection_degraded_since is not None
                else None
            ),
            "connection_recovered_at": (
                connection_recovered_at.isoformat()
                if connection_recovered_at is not None
                else None
            ),
            "connection_retry_after_seconds": (
                getattr(
                    self.coordinator,
                    "connection_retry_after_seconds",
                    None,
                )
            ),
            "connection_last_error": getattr(
                self.coordinator,
                "connection_last_error",
                None,
            ),
            "state": snapshot.mower_state,
            "state_name": snapshot.mower_state_name,
            "task_status": snapshot.mowing_task_status,
            "task_status_name": snapshot.mowing_task_status_name,
            "task_status_source": getattr(snapshot, "task_status_source", None),
            "mowing_session_active": getattr(
                snapshot,
                "mowing_session_active",
                None,
            ),
            "task_resumable": getattr(snapshot, "task_resumable", None),
            "last_scheduled_run": getattr(self.coordinator, "last_scheduled_run", None),
            "mowing_automation": (
                automation.summary
                if (automation := getattr(self.coordinator, "mowing_automation", None))
                is not None
                else {
                    "version": 1, "configured": False,
                    "entry_id": self.coordinator.entry.entry_id,
                }
            ),
            "scheduled_automation": (
                manager.summary if (manager := getattr(self, "_managed_mowing", None))
                else None
            ),
            "recent_scheduled_runs": self.coordinator.scheduled_run_history.recent()
            if hasattr(self.coordinator, "scheduled_run_history") else [],
            "unknown_property_count": len(
                getattr(device, "unknown_properties", {}) or {}
            ),
            "realtime_property_count": len(
                getattr(device, "realtime_properties", {}) or {}
            ),
            "last_realtime_method": snapshot.last_realtime_method,
            "error_code": snapshot.error_code,
            "error_name": snapshot.error_name,
            "error_text": snapshot.error_text,
            "error_display": snapshot.error_display,
            "error_source": getattr(snapshot, "error_source", None),
            "status_notice_code": getattr(snapshot, "status_notice_code", None),
            "status_notice_name": getattr(snapshot, "status_notice_name", None),
            "status_notice_display": getattr(
                snapshot,
                "status_notice_display",
                None,
            ),
            "status_notice_tier": getattr(
                snapshot,
                "status_notice_tier",
                None,
            ),
            "status_notice_source": getattr(
                snapshot,
                "status_notice_source",
                None,
            ),
            "raw_error_code": getattr(snapshot, "raw_error_code", None),
            "realtime_error_code": getattr(snapshot, "realtime_error_code", None),
            "mowing_mode": snapshot.mowing_mode,
            "mowing_mode_name": snapshot.mowing_mode_name,
            "mowed_area": snapshot.mowed_area,
            "mowing_time": snapshot.mowing_time,
            **observed_mowing_time_attributes(self.coordinator),
            "active_segment_count": getattr(snapshot, "active_segment_count", None),
            "current_zone_id": getattr(snapshot, "current_zone_id", None),
            "current_zone_name": getattr(snapshot, "current_zone_name", None),
            "child_lock": snapshot.child_lock,
            "online": snapshot.online,
            "device_connected": getattr(snapshot, "device_connected", None),
            "cloud_connected": getattr(snapshot, "cloud_connected", None),
            "charging": snapshot.charging,
            "raw_charging": snapshot.raw_charging,
            "started": snapshot.started,
            "raw_started": snapshot.raw_started,
            "returning": snapshot.returning,
            "raw_returning": snapshot.raw_returning,
            "docked": snapshot.docked,
            "raw_docked": snapshot.raw_docked,
            "mapping_available": snapshot.mapping_available,
            "scheduled_mow": snapshot.scheduled_mow,
            "shortcut_task": snapshot.shortcut_task,
            "serial_number": snapshot.serial_number,
            "cloud_update_time": snapshot.cloud_update_time,
            "capabilities": list(snapshot.capabilities),
            "feature_capabilities": resolved_feature_capabilities(
                snapshot,
                descriptor=getattr(self, "_descriptor", None),
                observed=observed_features,
                advertised=advertised_features,
            ),
            "selected_mowing_action": self.coordinator.selected_mowing_action,
            "selected_mowing_action_label": mowing_action_label(
                self.coordinator.selected_mowing_action
            ),
            "selected_map_index": selected_map_index,
            "selected_map_label": self._selected_map_label(maps, selected_map_index),
            "selected_map_matches_active_app_map": (
                selected_map_index == active_app_map_index
                if isinstance(selected_map_index, int)
                and isinstance(active_app_map_index, int)
                else None
            ),
            "selected_map_preference_available": current_map_preference is not None,
            "selected_map_preference": current_map_preference,
            "selected_map_preference_mode": (
                current_map_preference.get("mode_name")
                if isinstance(current_map_preference, dict)
                else None
            ),
            "selected_map_preference_area_count": (
                current_map_preference.get("area_count")
                if isinstance(current_map_preference, dict)
                else None
            ),
            "selected_map_preference_count": (
                current_map_preference.get("preference_count")
                if isinstance(current_map_preference, dict)
                else None
            ),
            "selected_contour_id": self._selected_contour_id(contour_entries),
            "selected_contour_label": self._selected_contour_label(contour_entries),
            "selected_zone_id": self._selected_zone_id(zone_entries),
            "selected_zone_preference_available": current_zone_preference is not None,
            "selected_zone_preference": current_zone_preference,
            "selected_spot_id": self._selected_spot_id(spot_entries),
            "available_map_indices": [entry["map_index"] for entry in maps],
            "available_map_labels": [entry["label"] for entry in maps],
            "available_contour_ids": [
                list(entry["contour_id"]) for entry in contour_entries
            ],
            "available_contour_labels": [entry["label"] for entry in contour_entries],
            "available_zone_ids": [entry["area_id"] for entry in zone_entries],
            "available_spot_ids": [entry["spot_id"] for entry in spot_entries],
            "app_current_map_index": active_app_map_index,
            "app_current_map_label": self._selected_map_label(
                maps,
                active_app_map_index,
            ),
            "app_map_count": (
                self.coordinator.app_maps.get("created_map_count")
                if isinstance(self.coordinator.app_maps, dict)
                else None
            ),
            "app_map_slot_count": (
                self.coordinator.app_maps.get("map_count")
                if isinstance(self.coordinator.app_maps, dict)
                else None
            ),
            "vector_map_available": (
                vector_map_details.get("available")
                if vector_map_details is not None
                else None
            ),
            "available_vector_map_count": self._available_vector_map_count(
                vector_map_details
            ),
            "available_vector_map_names": available_vector_map_names,
            "current_vector_map_id": current_vector_map.get("map_id")
            if current_vector_map
            else None,
            "current_vector_map_name": self._current_vector_map_name(
                current_vector_map
            ),
            "current_vector_map_contour_count": current_vector_map.get("contour_count")
            if current_vector_map
            else None,
            "current_vector_map_has_live_path": current_vector_map.get("has_live_path")
            if current_vector_map
            else None,
            "current_vector_map_mow_path_point_count": current_vector_map.get(
                "mow_path_point_count"
            )
            if current_vector_map
            else None,
            # Deprecated public aliases. Entity registry keys and vendor
            # protocol fields remain unchanged while automations migrate.
            "raw_state": snapshot.state,
            "raw_state_name": snapshot.state_name,
            "raw_task_status": snapshot.task_status,
            "raw_task_status_name": snapshot.task_status_name,
            "cleaning_mode": snapshot.cleaning_mode,
            "cleaning_mode_name": snapshot.cleaning_mode_name,
            "cleaned_area": snapshot.cleaned_area,
            "cleaning_time": snapshot.cleaning_time,
            "scheduled_clean": snapshot.scheduled_clean,
        }

    async def async_start_mowing(self) -> None:
        """Start or resume mowing."""
        cancel_managed_mowing(self.coordinator)
        action = self.coordinator.selected_mowing_action
        runtime_cache = getattr(self.coordinator, "runtime_telemetry_cache", None)
        observed_generation = runtime_mission_session_generation(runtime_cache)
        new_session: bool | None = False
        if action == MOWING_ACTION_EDGE:
            map_index = self._task_map_index()
            contour_entries = current_contour_entries(
                self.coordinator.vector_map_details,
                self.coordinator.app_maps,
                self.coordinator.batch_device_data,
                selected_map_index=self.coordinator.selected_map_index,
            )
            contour_id = self._selected_contour_id(contour_entries)
            if contour_id is None:
                raise HomeAssistantError(
                    "No current-map edge contour is available to start."
                )
            await _async_run_targeted_mowing_command(
                self.coordinator.client.async_start_edge_mowing(
                    [list(contour_id)], expected_map_index=map_index,
                )
            )
            new_session = True
        elif action == MOWING_ACTION_ZONE:
            map_index = self._task_map_index()
            zone_entries = current_zone_entries(
                self.coordinator.batch_device_data,
                self.coordinator.app_maps,
                getattr(self.coordinator, "vector_map_details", None),
                selected_map_index=self.coordinator.selected_map_index,
            )
            zone_id = self._selected_zone_id(zone_entries)
            if zone_id is None:
                raise HomeAssistantError("No current-map zone is available to start.")
            await _async_run_targeted_mowing_command(
                self.coordinator.client.async_start_zone_mowing(
                    [zone_id], expected_map_index=map_index,
                )
            )
            new_session = True
        elif action == MOWING_ACTION_SPOT:
            map_index = self._task_map_index()
            spot_entries = current_spot_entries(
                self.coordinator.app_maps,
                self.coordinator.batch_device_data,
                selected_map_index=self.coordinator.selected_map_index,
            )
            spot_id = self._selected_spot_id(spot_entries)
            if spot_id is None:
                raise HomeAssistantError("No current-map spot is available to start.")
            await _async_run_targeted_mowing_command(
                self.coordinator.client.async_start_spot_mowing(
                    [spot_id], expected_map_index=map_index,
                )
            )
            new_session = True
        else:
            new_session = await self.coordinator.client.async_start_mowing()
        if new_session is True:
            begin_runtime_mission_session(
                runtime_cache,
                observed_generation=observed_generation,
                session_started_at=time(),
            )
        await self.coordinator.async_request_refresh()

    async def async_start_scheduled_mowing(self, **kwargs: Any) -> dict[str, Any]:
        """Run an explicit scheduled task with refreshed eligibility evidence."""
        managed = bool(
            kwargs.get("defer_minutes") or kwargs.get("resume_when_allowed")
            or kwargs.get("interruption", "none") != "none"
        )
        manager: ManagedMowing | None = getattr(self, "_managed_mowing", None)
        if managed or (manager and manager.record):
            if manager is None:
                return _publish(
                    self, kwargs.get("task_type", "all"), "skipped",
                    "managed_automation_unavailable",
                )
            return await manager.async_request(kwargs)
        arguments = {key: value for key, value in kwargs.items() if key not in {
            "defer_minutes", "interruption", "resume_when_allowed", "recovery_minutes",
            "automation_entity", "run_id",
        }}
        return await async_start_scheduled_mowing(self, **arguments)

    async def async_set_rotation_zone_rest_days(
        self, zone_id: int, rest_days: int | None = None, map_index: int | None = None,
    ) -> None:
        """Give one zone its own rotation rest days; omit them to use the default."""
        runtime = getattr(self.coordinator, "mowing_automation", None)
        if runtime is None:
            raise HomeAssistantError("Set up Mowing automation first")
        await runtime.async_set_zone_rest_days(zone_id, rest_days, map_index=map_index)

    async def async_cancel_scheduled_mowing(self) -> None:
        """Cancel pending starts and recovery without moving the mower."""
        if self._managed_mowing:
            await self._managed_mowing.async_cancel()

    async def async_start_zone_mowing(
        self, zone_ids: list[int], *, require_inactive_task: bool = False,
        expected_map_index: int | None = None,
        _admission: Callable[[], bool] | None = None,
    ) -> None:
        """Start mowing for one or more explicit current-map zones."""
        if not require_inactive_task:
            cancel_managed_mowing(self.coordinator)
        if not zone_ids:
            raise HomeAssistantError("At least one zone id is required.")
        map_index = self._task_map_index(expected_map_index)
        zone_entries = current_zone_entries(
            self.coordinator.batch_device_data,
            self.coordinator.app_maps,
            getattr(self.coordinator, "vector_map_details", None),
            selected_map_index=self.coordinator.selected_map_index,
        )
        normalized = [int(zone_id) for zone_id in zone_ids]
        self._ensure_requested_ids_available(
            normalized,
            available_ids=[int(entry["area_id"]) for entry in zone_entries],
            target_name="Zone",
        )
        runtime_cache = getattr(self.coordinator, "runtime_telemetry_cache", None)
        observed_generation = runtime_mission_session_generation(runtime_cache)
        await _async_run_targeted_mowing_command(
            self.coordinator.client.async_start_zone_mowing(
                normalized, expected_map_index=map_index,
                **scheduled_control_fields(require_inactive_task, _admission),
            )
        )
        self.coordinator.selected_mowing_action = MOWING_ACTION_ZONE
        self.coordinator.selected_zone_id = (
            normalized[0] if len(normalized) == 1 else None
        )
        self.coordinator.selected_spot_id = None
        self.coordinator.selected_contour_id = None
        begin_runtime_mission_session(
            runtime_cache,
            observed_generation=observed_generation,
            session_started_at=time(),
        )
        await self.coordinator.async_request_refresh()

    async def async_start_spot_mowing(
        self, spot_ids: list[int], *, require_inactive_task: bool = False,
        expected_map_index: int | None = None,
        _admission: Callable[[], bool] | None = None,
    ) -> None:
        """Start mowing for one or more explicit current-map spot ids."""
        if not require_inactive_task:
            cancel_managed_mowing(self.coordinator)
        if not spot_ids:
            raise HomeAssistantError("At least one spot id is required.")
        map_index = self._task_map_index(expected_map_index)
        spot_entries = current_spot_entries(
            self.coordinator.app_maps,
            self.coordinator.batch_device_data,
            selected_map_index=self.coordinator.selected_map_index,
        )
        normalized = [int(spot_id) for spot_id in spot_ids]
        self._ensure_requested_ids_available(
            normalized,
            available_ids=[int(entry["spot_id"]) for entry in spot_entries],
            target_name="Spot",
        )
        runtime_cache = getattr(self.coordinator, "runtime_telemetry_cache", None)
        observed_generation = runtime_mission_session_generation(runtime_cache)
        await _async_run_targeted_mowing_command(
            self.coordinator.client.async_start_spot_mowing(
                normalized, expected_map_index=map_index,
                **scheduled_control_fields(require_inactive_task, _admission),
            )
        )
        self.coordinator.selected_mowing_action = MOWING_ACTION_SPOT
        self.coordinator.selected_spot_id = (
            normalized[0] if len(normalized) == 1 else None
        )
        self.coordinator.selected_zone_id = None
        self.coordinator.selected_contour_id = None
        begin_runtime_mission_session(
            runtime_cache,
            observed_generation=observed_generation,
            session_started_at=time(),
        )
        await self.coordinator.async_request_refresh()

    async def async_start_edge_mowing(
        self, contour_ids: list[list[int]], *, require_inactive_task: bool = False,
        expected_map_index: int | None = None,
        _admission: Callable[[], bool] | None = None,
    ) -> None:
        """Start mowing for one or more explicit current-map edge contour ids."""
        if not require_inactive_task:
            cancel_managed_mowing(self.coordinator)
        normalized = _normalize_contour_ids(contour_ids)
        map_index = self._task_map_index(expected_map_index)
        self._ensure_contour_ids_available(normalized)
        runtime_cache = getattr(self.coordinator, "runtime_telemetry_cache", None)
        observed_generation = runtime_mission_session_generation(runtime_cache)
        await _async_run_targeted_mowing_command(
            self.coordinator.client.async_start_edge_mowing(
                normalized, expected_map_index=map_index,
                **scheduled_control_fields(require_inactive_task, _admission),
            )
        )
        self.coordinator.selected_mowing_action = MOWING_ACTION_EDGE
        self.coordinator.selected_contour_id = (
            (normalized[0][0], normalized[0][1]) if len(normalized) == 1 else None
        )
        self.coordinator.selected_zone_id = None
        self.coordinator.selected_spot_id = None
        begin_runtime_mission_session(
            runtime_cache,
            observed_generation=observed_generation,
            session_started_at=time(),
        )
        await self.coordinator.async_request_refresh()

    async def async_start_point_patrol(
        self, point_ids: list[int] | None = None, zone_ids: list[int] | None = None
    ) -> None:
        """Visit configured patrol points on the active map without mowing."""
        map_index = self._task_map_index()
        normalized: list[int] | None = None
        if zone_ids is not None:
            if not zone_ids:
                raise HomeAssistantError("At least one zone id is required.")
            requested_zone_ids = [int(zone_id) for zone_id in zone_ids]
            self._ensure_requested_ids_available(
                requested_zone_ids,
                available_ids=[int(entry["area_id"]) for entry in current_zone_entries(
                    self.coordinator.batch_device_data,
                    self.coordinator.app_maps,
                    getattr(self.coordinator, "vector_map_details", None),
                    selected_map_index=self.coordinator.selected_map_index,
                )],
                target_name="Zone",
            )
            point_ids = current_app_map_patrol_point_ids_in_zones(
                self.coordinator.app_maps, requested_zone_ids
            )
            if not point_ids:
                raise HomeAssistantError("No patrol point lies in the selected zones.")
        if point_ids is not None:
            if not point_ids:
                raise HomeAssistantError("At least one patrol point id is required.")
            normalized = [int(point_id) for point_id in point_ids]
            self._ensure_requested_ids_available(
                normalized,
                available_ids=current_app_map_patrol_point_ids(
                    self.coordinator.app_maps
                ),
                target_name="Patrol point",
            )
        await _async_run_targeted_mowing_command(
            self.coordinator.client.async_start_point_patrol(
                normalized, expected_map_index=map_index,
            )
        )
        await self.coordinator.async_request_refresh()

    async def async_start_edge_patrol(
        self, contour_ids: list[list[int]] | None = None
    ) -> None:
        """Patrol current-map edge contours; default to each zone's outer edge."""
        map_index = self._task_map_index()
        if contour_ids is None:
            contour_ids = self._outer_edge_contour_ids()
            if not contour_ids:
                raise HomeAssistantError("No zone edge is available on this map.")
        normalized = _normalize_contour_ids(contour_ids)
        self._ensure_contour_ids_available(normalized)
        await _async_run_targeted_mowing_command(
            self.coordinator.client.async_start_edge_patrol(
                normalized, expected_map_index=map_index,
            )
        )
        await self.coordinator.async_request_refresh()

    async def async_download_session_photos(
        self, session_count: int = 1
    ) -> dict[str, Any]:
        """Save photos of the latest finished task sessions to the media folder."""
        from .session_photo_archive import async_archive_session_photos

        async with self._session_photo_lock:
            return await async_archive_session_photos(
                self.hass, self.coordinator.client, self.entity_id,
                session_count=session_count,
            )

    async def async_download_person_photo(
        self, detected_at: datetime | None = None
    ) -> dict[str, Any]:
        """Save the photo of a person detection to the media folder."""
        from .session_photo_archive import async_archive_person_photo

        if detected_at is None:
            detected_at = latest_person_detection(
                self.coordinator.mower_condition_history.recent()
            )
            if detected_at is None:
                raise HomeAssistantError("No person detection has been observed.")
        async with self._session_photo_lock:
            return await async_archive_person_photo(
                self.hass, self.coordinator.client, self.entity_id,
                detected_at=dt_util.as_timestamp(detected_at),
            )

    async def async_switch_current_map(self, map_index: int) -> None:
        """Switch the mower's active app map."""
        normalized_map_index = int(map_index)
        self._ensure_known_map_index(normalized_map_index)
        await _async_run_targeted_mowing_command(
            self.coordinator.async_switch_current_map(normalized_map_index)
        )

    async def async_set_georeference(self, **fields: Any) -> None:
        """Store the map-to-GPS calibration without reloading the mower."""
        try:
            store_georeference(
                self.hass, self.coordinator.entry, Georeference.parse(fields),
                app_maps=self.coordinator.app_maps,
                map_index=current_georeference_map_index(self.coordinator),
                expected_map_index=fields.get("map_index"),
                expected_map_revision=fields.get("map_revision"),
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    async def async_clear_georeference(self, **fields: Any) -> None:
        """Remove the map-to-GPS calibration without reloading the mower."""
        try:
            store_georeference(
                self.hass, self.coordinator.entry, None,
                app_maps=self.coordinator.app_maps,
                map_index=current_georeference_map_index(self.coordinator),
                expected_map_index=fields.get("map_index"),
                expected_map_revision=fields.get("map_revision"),
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    async def async_cancel_current_task(self) -> None:
        """End the current mower task without returning to the dock."""
        cancel_managed_mowing(self.coordinator)
        await _async_run_targeted_mowing_command(
            self.coordinator.async_cancel_current_task()
        )

    async def async_plan_zone_mowing_preference_update(
        self,
        zone_id: int | None = None,
        execute: bool = False,
        confirm_preference_write: bool = False,
        **changes: Any,
    ) -> None:
        """Build or execute a scoped preference update for the selected map/zone."""
        requested_changes = preference_change_request(changes)
        _guard_preference_write_request(
            SimpleNamespace(
                data={
                    ATTR_EXECUTE: execute,
                    ATTR_CONFIRM_PREFERENCE_WRITE: confirm_preference_write,
                }
            )
        )
        await async_update_selected_mowing_preference(
            self.coordinator,
            changes=requested_changes,
            zone_id=zone_id,
            execute=execute,
            confirm_write=confirm_preference_write,
        )

    async def async_plan_map_preference_mode_update(
        self,
        preference_mode: Any,
        execute: bool = False,
        confirm_preference_write: bool = False,
    ) -> None:
        """Build or execute a map-scoped preference-mode update."""
        await self.async_plan_zone_mowing_preference_update(
            preference_mode=normalize_mowing_preference_mode(preference_mode),
            execute=execute,
            confirm_preference_write=confirm_preference_write,
        )

    async def async_pause(self) -> None:
        """Pause mowing."""
        cancel_managed_mowing(self.coordinator)
        await self.coordinator.client.async_pause()
        await self.coordinator.async_request_refresh()

    async def async_dock(self) -> None:
        """Return to base."""
        cancel_managed_mowing(self.coordinator)
        await self.coordinator.client.async_dock()
        await self.coordinator.async_request_refresh()

    def _selected_zone_id(self, zone_entries: list[dict[str, object]]) -> int | None:
        """Return a valid selected zone id or the first available option."""
        selected = self.coordinator.selected_zone_id
        if selected is not None and any(
            entry["area_id"] == selected for entry in zone_entries
        ):
            return selected
        if zone_entries:
            return int(cast(int, zone_entries[0]["area_id"]))
        return None

    def _selected_contour_id(
        self,
        contour_entries: list[dict[str, object]],
    ) -> tuple[int, int] | None:
        """Return a valid selected contour id or the first available option."""
        selected = self.coordinator.selected_contour_id
        if selected is not None and any(
            entry["contour_id"] == selected for entry in contour_entries
        ):
            return selected
        if contour_entries:
            contour_id = contour_entries[0]["contour_id"]
            if isinstance(contour_id, tuple):
                return contour_id
        return None

    def _selected_contour_label(
        self,
        contour_entries: list[dict[str, object]],
    ) -> str | None:
        """Return the selected contour label when one is available."""
        contour_id = self._selected_contour_id(contour_entries)
        if contour_id is None:
            return None
        return contour_label(contour_id)

    def _selected_spot_id(self, spot_entries: list[dict[str, object]]) -> int | None:
        """Return a valid selected spot id or the first available option."""
        selected = self.coordinator.selected_spot_id
        if selected is not None and any(
            entry["spot_id"] == selected for entry in spot_entries
        ):
            return selected
        if spot_entries:
            return int(cast(int, spot_entries[0]["spot_id"]))
        return None

    def _selected_map_index(self, maps: list[dict[str, object]]) -> int | None:
        """Return the selected app-map index or the active fallback."""
        if not maps:
            return None
        return current_map_index(
            self.coordinator.app_maps,
            self.coordinator.batch_device_data,
            selected_map_index=self.coordinator.selected_map_index,
        )

    def _selected_map_label(
        self,
        maps: list[dict[str, object]],
        selected_map_index: int | None,
    ) -> str | None:
        """Return the display label for the selected app map."""
        if selected_map_index is None:
            return None
        for entry in maps:
            if entry["map_index"] == selected_map_index:
                return str(entry["label"])
        return None

    def _task_map_index(self, expected_map_index: int | None = None) -> int:
        """Capture the active map used to validate targets before queueing."""
        self._ensure_selected_map_matches_active()
        map_index = active_map_index(self.coordinator.app_maps)
        if map_index is None:
            raise HomeAssistantError("The active mower map could not be verified.")
        if expected_map_index is not None:
            from .dreame_lawn_mower_client.client_task_control import (
                require_task_map_index,
            )

            try:
                require_task_map_index(
                    expected_map_index, map_index, task_name="targeted mowing",
                )
            except DreameLawnMowerConnectionError as err:
                raise HomeAssistantError(str(err)) from err
        return map_index

    def _ensure_selected_map_matches_active(self) -> None:
        """Block scoped zone/spot starts when the mower is on another app map."""
        selected_map_index = self._selected_map_index(
            map_entries(
                self.coordinator.app_maps,
                self.coordinator.batch_device_data,
            )
        )
        active_map_index = (
            self.coordinator.app_maps.get("current_map_index")
            if isinstance(self.coordinator.app_maps, dict)
            else None
        )
        if (
            isinstance(selected_map_index, int)
            and isinstance(active_map_index, int)
            and selected_map_index != active_map_index
        ):
            raise HomeAssistantError(
                "Selected map does not match the active mower map. "
                "Switch the active map in the Dreame app first."
            )

    def _outer_edge_contour_ids(self) -> list[list[int]]:
        """Return contour index 0 of every zone, as tapping zones in the app."""
        return sorted(
            [list(entry["contour_id"]) for entry in current_contour_entries(
                getattr(self.coordinator, "vector_map_details", None),
                self.coordinator.app_maps,
                self.coordinator.batch_device_data,
                selected_map_index=self.coordinator.selected_map_index,
            )
            if isinstance(entry.get("contour_id"), tuple)
            and len(entry["contour_id"]) == 2
            and entry["contour_id"][1] == 0]
        )

    def _ensure_contour_ids_available(self, contour_ids: list[list[int]]) -> None:
        """Reject edge contour ids that are absent from current-map metadata."""
        contour_entries = current_contour_entries(
            getattr(self.coordinator, "vector_map_details", None),
            self.coordinator.app_maps,
            self.coordinator.batch_device_data,
            selected_map_index=self.coordinator.selected_map_index,
        )
        available = {
            tuple(entry["contour_id"])
            for entry in contour_entries
            if isinstance(entry.get("contour_id"), tuple)
        }
        missing = [
            tuple(contour_id)
            for contour_id in contour_ids
            if tuple(contour_id) not in available
        ]
        if missing:
            missing_text = ", ".join(str(contour_id) for contour_id in missing)
            available_text = ", ".join(
                str(contour_id) for contour_id in sorted(available)
            )
            raise HomeAssistantError(
                f"Edge contour {missing_text} is not available on the active map. "
                f"Available contour ids: {available_text or 'none'}."
            )

    def _ensure_known_map_index(self, map_index: int) -> None:
        """Validate that a requested map index exists in cached app-map metadata."""
        known_maps = map_entries(
            self.coordinator.app_maps,
            self.coordinator.batch_device_data,
        )
        if any(entry["map_index"] == map_index for entry in known_maps):
            return
        raise HomeAssistantError(f"Map index {map_index} is not available.")

    @staticmethod
    def _ensure_requested_ids_available(
        requested_ids: list[int],
        *,
        available_ids: list[int],
        target_name: str,
    ) -> None:
        """Reject explicit scoped ids that are absent from current-map metadata."""
        missing = [
            target_id for target_id in requested_ids if target_id not in available_ids
        ]
        if not missing:
            return
        missing_text = ", ".join(f"#{target_id}" for target_id in missing)
        available_text = ", ".join(f"#{target_id}" for target_id in available_ids)
        if not available_text:
            available_text = "none"
        subject = target_name if len(missing) == 1 else f"{target_name}s"
        verb = "is" if len(missing) == 1 else "are"
        raise HomeAssistantError(
            f"{subject} {missing_text} {verb} not available on the active map. "
            f"Available {target_name.lower()} ids: {available_text}."
        )

    def _resolve_zone_id(
        self,
        zone_entries: list[dict[str, object]],
        *,
        zone_id: int | None = None,
    ) -> int:
        """Return a valid scoped zone id for a preference plan request."""
        if zone_id is not None:
            target_zone_id = int(zone_id)
            if any(entry["area_id"] == target_zone_id for entry in zone_entries):
                return target_zone_id
            raise HomeAssistantError(
                f"Zone #{target_zone_id} is not available on the selected map."
            )

        selected_zone_id = self._selected_zone_id(zone_entries)
        if selected_zone_id is not None:
            return selected_zone_id
        raise HomeAssistantError(
            "No current-map zone is available for mowing preference planning."
        )

    def _zone_label_for_id(
        self,
        zone_entries: list[dict[str, object]],
        zone_id: int,
    ) -> str | None:
        """Return a stable label for a zone id within the current scope."""
        for entry in zone_entries:
            if entry["area_id"] == zone_id:
                return str(entry["label"])
        return None

    def _selected_zone_preference(
        self,
        selected_map_index: int | None,
        zone_entries: list[dict[str, object]],
    ) -> dict[str, Any] | None:
        """Return a compact preference summary for the selected/current zone."""
        zone_id = self._selected_zone_id(zone_entries)
        if zone_id is None or selected_map_index is None:
            return None

        preference_map = self._batch_preference_map_entry(selected_map_index)
        if preference_map is None:
            return None

        preferences = preference_map.get("preferences")
        if not isinstance(preferences, list):
            return None

        for preference in preferences:
            if not isinstance(preference, dict):
                continue
            if preference.get("area_id") != zone_id:
                continue
            summary = {
                "map_index": selected_map_index,
                "area_id": zone_id,
                "label": self._zone_label_for_id(zone_entries, zone_id),
                "mode": preference_map.get("mode"),
                "mode_name": preference_map.get("mode_name"),
                "reported_version": preference.get("reported_version"),
                "mowing_height_cm": preference.get("mowing_height_cm"),
                "efficient_mode_name": preference.get("efficient_mode_name"),
                "mowing_direction_mode_name": preference.get(
                    "mowing_direction_mode_name"
                ),
                "mowing_direction_method_name": preference.get(
                    "mowing_direction_method_name"
                ),
                "mowing_direction_degrees": preference.get("mowing_direction_degrees"),
                "edge_mowing_auto": preference.get("edge_mowing_auto"),
                "edge_mowing_walk_mode_name": preference.get(
                    "edge_mowing_walk_mode_name"
                ),
                "turning_method_name": preference.get("turning_method_name"),
                "edge_mowing_obstacle_avoidance": preference.get(
                    "edge_mowing_obstacle_avoidance"
                ),
                "cutter_position_name": preference.get("cutter_position_name"),
                "edge_mowing_num": preference.get("edge_mowing_num"),
                "obstacle_avoidance_enabled": preference.get(
                    "obstacle_avoidance_enabled"
                ),
                "obstacle_avoidance_height_cm": preference.get(
                    "obstacle_avoidance_height_cm"
                ),
                "obstacle_avoidance_distance_cm": preference.get(
                    "obstacle_avoidance_distance_cm"
                ),
                "obstacle_avoidance_ai_classes": preference.get(
                    "obstacle_avoidance_ai_classes"
                ),
                "edge_mowing_safe": preference.get("edge_mowing_safe"),
                "edge_cutting_attachment": preference.get("edge_cutting_attachment"),
            }
            return {
                key: value
                for key, value in summary.items()
                if value not in (None, [], {})
            }
        return None

    def _selected_map_preference(
        self,
        selected_map_index: int | None,
        maps: list[dict[str, object]],
    ) -> dict[str, Any] | None:
        """Return a compact preference summary for the selected/current map."""
        if selected_map_index is None:
            return None

        preference_map = self._batch_preference_map_entry(selected_map_index)
        if preference_map is None:
            return None

        preferences = preference_map.get("preferences")
        summary = {
            "map_index": selected_map_index,
            "label": self._selected_map_label(maps, selected_map_index),
            "mode": preference_map.get("mode"),
            "mode_name": preference_map.get("mode_name"),
            "area_count": preference_map.get("area_count"),
            "preference_count": len(preferences)
            if isinstance(preferences, list)
            else None,
        }
        return {
            key: value for key, value in summary.items() if value not in (None, [], {})
        }

    def _batch_preference_map_entry(
        self,
        map_index: int,
    ) -> dict[str, Any] | None:
        """Return the decoded batch preference entry for one app map index."""
        batch_data = (
            self.coordinator.batch_device_data
            if isinstance(self.coordinator.batch_device_data, dict)
            else None
        )
        preferences = (
            batch_data.get("batch_mowing_preferences")
            if batch_data is not None
            else None
        )
        maps = preferences.get("maps") if isinstance(preferences, dict) else None
        if not isinstance(maps, list):
            return None
        for entry in maps:
            if isinstance(entry, dict) and entry.get("idx") == map_index:
                return entry
        return None

    def _current_vector_map_entry(
        self,
        vector_map_details: dict[str, Any] | None,
        active_app_map_index: int | None,
    ) -> dict[str, Any] | None:
        """Return the vector-map entry for the mower's active app map."""
        if not isinstance(vector_map_details, dict):
            return None

        maps = vector_map_details.get("maps")
        if isinstance(maps, list) and isinstance(active_app_map_index, int):
            for entry in maps:
                if (
                    isinstance(entry, dict)
                    and entry.get("map_index") == active_app_map_index
                ):
                    return entry

        if (
            isinstance(active_app_map_index, int)
            and vector_map_details.get("map_index") == active_app_map_index
        ):
            return vector_map_details
        return None

    def _available_vector_map_count(
        self,
        vector_map_details: dict[str, Any] | None,
    ) -> int | None:
        """Return the known vector-map count when available."""
        if not isinstance(vector_map_details, dict):
            return None

        count = vector_map_details.get("available_map_count")
        if isinstance(count, int):
            return count

        maps = vector_map_details.get("maps")
        if isinstance(maps, list):
            return len([entry for entry in maps if isinstance(entry, dict)])
        return None

    def _available_vector_map_names(
        self,
        vector_map_details: dict[str, Any] | None,
    ) -> list[str]:
        """Return compact names for all cached vector maps."""
        if not isinstance(vector_map_details, dict):
            return []

        names = vector_map_details.get("map_names")
        if isinstance(names, list):
            return [
                name.strip() for name in names if isinstance(name, str) and name.strip()
            ]

        result: list[str] = []
        maps = vector_map_details.get("maps")
        if not isinstance(maps, list):
            return result

        for entry in maps:
            if not isinstance(entry, dict):
                continue
            name = self._current_vector_map_name(entry)
            if name is not None:
                result.append(name)
        return result

    def _current_vector_map_name(
        self,
        current_vector_map: dict[str, Any] | None,
    ) -> str | None:
        """Return a stable display name for the current vector map."""
        if not isinstance(current_vector_map, dict):
            return None

        name = current_vector_map.get("map_name")
        if isinstance(name, str) and name.strip():
            return name.strip()

        map_id = current_vector_map.get("map_id")
        if isinstance(map_id, int):
            return f"Map {map_id}"
        return None
