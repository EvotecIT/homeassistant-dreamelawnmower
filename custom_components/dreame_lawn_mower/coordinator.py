"""Coordinator for Dreame lawn mower updates."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

if TYPE_CHECKING:
    from .dreame_lawn_mower_client.real_scene import RealSceneImage
    from .managed_mowing import ManagedMowing
    from .mowing_automation import MowingAutomation
    from .observation_checkpoint import ObservationCheckpoint
    from .option_updates import EntryUpdateSnapshot
    from .task_history_store import TaskHistoryOwner
    from .video_lan_cache import DreameLawnMowerVideoLanCache
    from .video_provisioning_cache import DreameLawnMowerVideoProvisioningCache

from .api import (
    DreameLawnMowerClient,
    DreameLawnMowerDescriptor,
    DreameLawnMowerFirmwareUpdateSupport,
    DreameLawnMowerSnapshot,
    DreameLawnMowerWorkLogTotals,
)
from .const import (
    CONF_ACCOUNT_TYPE,
    CONF_COUNTRY,
    CONF_DID,
    CONF_HOST,
    CONF_MAC,
    CONF_MODEL,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_USERNAME,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    DOMAIN,
)
from .control_options import active_map_index
from .coordinator_connectivity import DreameLawnMowerConnectivityMixin
from .coordinator_refresh import (
    METADATA_REFRESH_CONCURRENCY,
    DreameLawnMowerRefreshMixin,
    runtime_tracking_active,
)
from .diagnostic_events import DreameLawnMowerDiagnosticEventStore
from .dreame_lawn_mower_client.exceptions import (
    DreameLawnMowerConnectionError,
    attempted_write_fields,
)
from .dreame_lawn_mower_client.feature_capabilities import (
    FEATURE_LIVE_VIDEO,
    FEATURE_POINT_CLOUD,
    snapshot_advertises_feature,
)
from .dreame_lawn_mower_client.map_inventory import advertised_map_revisions
from .dreame_lawn_mower_client.models import (
    DreameLawnMowerStatusBlob,
    display_name_for_model,
)
from .dreame_lawn_mower_client.schedule import (
    decode_schedule_payload_text,
    encode_schedule_payload_text,
)
from .dreame_lawn_mower_client.scheduled_run_history import ScheduledRunHistory
from .dreame_lawn_mower_client.zone_mowing_history import (
    ZoneMowingHistory,
    async_get_zone_mowing_records,
)
from .map_preview import CONF_MAP_RESTART_PREVIEW, RestartMapPreview
from .map_switch_refresh import (
    async_flush_restart_preview,
    async_prepare_map_switch_metadata,
    observe_map_switch,
)
from .mower_condition_history import MowerConditionHistory
from .mowing_height import guard_mowing_height_changes
from .performance import DreameLawnMowerPerformanceTracker
from .preference_cache import (
    PendingPreferenceConfirmation,
    invalidate_preference_confirmations,
    merge_confirmed_preference_readback,
    merge_mowing_preference_readbacks,
    mowing_preference_map_read_complete,
    mowing_preference_optional_fallback_complete,
    mowing_preferences_need_optional_fallback,
    reconcile_pending_preference_readbacks,
    retain_confirmed_preference_write,
    retain_preference_confirmations_for_maps,
    retire_replaced_map_confirmations,
)
from .runtime_cache import (
    DreameLawnMowerRuntimeTelemetryCache,
    observe_runtime_session_state,
    runtime_mission_cached_session_identity,
    runtime_mission_completion_confirmed,
    runtime_mission_completion_rejected,
    runtime_mission_new_session,
    runtime_mission_new_session_evidence,
    runtime_mission_session_active,
    runtime_mission_session_event_at,
    runtime_mission_session_generation,
    runtime_mission_session_identity,
    runtime_mission_session_started_at,
)
from .runtime_data import DreameLawnMowerConfigEntry
from .schedule_cache import (
    ScheduleActionReadBackoff,
    batch_schedule_version,
    has_complete_schedule_cache,
    invalidate_schedule_slot,
    merge_app_schedule_payload,
    merge_batch_schedule_payload,
    schedule_entry_has_usable_data,
    schedule_payload_has_usable_data,
    select_table_schedule_for_map,
)
from .session_timing import observe_mowing_time

CLIENT_UPDATE_SHUTDOWN_GRACE_SECONDS = 1.0

_LOGGER = logging.getLogger(__name__)

BATCH_DEVICE_DATA_REFRESH_INTERVAL = timedelta(minutes=15)
APP_MAP_REFRESH_INTERVAL = timedelta(minutes=5)
APP_MAP_OBJECT_REFRESH_INTERVAL = timedelta(minutes=30)
VECTOR_MAP_REFRESH_INTERVAL = timedelta(minutes=5)
WEATHER_PROTECTION_REFRESH_INTERVAL = timedelta(minutes=5)
MAINTENANCE_REFRESH_INTERVAL = timedelta(minutes=5)
VOICE_SETTINGS_REFRESH_INTERVAL = timedelta(minutes=5)
SCHEDULE_REFRESH_INTERVAL = timedelta(minutes=5)
FIRMWARE_UPDATE_REFRESH_INTERVAL = timedelta(minutes=15)
WORK_LOG_TOTALS_REFRESH_INTERVAL = timedelta(minutes=15)
ZONE_MOWING_HISTORY_REFRESH_INTERVAL = timedelta(minutes=5)
DEVICE_SNAPSHOT_GENERATION_HISTORY = 32
PENDING_SCHEDULE_PLAN_MAX_CONTRADICTORY_READS = 1
BATCH_SCHEDULE_RESULT_COALESCE_SECONDS = 1.0


_runtime_tracking_active = runtime_tracking_active


def _device_settings_read_succeeded(settings: Mapping[str, Any]) -> bool:
    """Return whether a settings payload contains a successful CFG read."""
    if "present_config_keys" not in settings:
        return False
    errors = settings.get("errors")
    return not (
        isinstance(errors, Sequence)
        and any(
            isinstance(error, Mapping) and error.get("stage") == "config"
            for error in errors
        )
    )


def _mowing_preferences_read_succeeded(
    settings: Mapping[str, Any],
) -> bool:
    """Return whether a preference payload contains usable current data."""
    maps = settings.get("maps")
    return bool(settings.get("available")) and bool(
        isinstance(maps, Sequence)
        and not isinstance(maps, str | bytes | bytearray)
        and (
            any(isinstance(entry, Mapping) for entry in maps)
            or (not maps and settings.get("map_inventory_authoritative") is True)
        )
    )


def _direct_mowing_preferences_read_complete(
    settings: Mapping[str, Any],
) -> bool:
    """Return whether every direct map supplied its preference records."""
    if not _mowing_preferences_read_succeeded(settings) or settings.get("errors"):
        return False
    maps = settings.get("maps")
    if not isinstance(maps, Sequence) or isinstance(maps, str | bytes | bytearray):
        return False
    for entry in maps:
        if not isinstance(entry, Mapping):
            return False
        mode = entry.get("mode")
        if (
            not isinstance(mode, int)
            or isinstance(mode, bool)
            or mode not in {0, 1}
            or not mowing_preference_map_read_complete(
                entry,
                require_version_evidence=True,
            )
            or (
                not entry.get("preferences")
                and not (
                    mode == 1
                    and entry.get("mode_name") == "custom"
                    and entry.get("advertised_area_ids") == []
                )
            )
        ):
            return False
    return True


def _batch_mowing_preferences_read_complete(
    settings: Mapping[str, Any],
    *,
    expected_map_indices: Sequence[int],
) -> bool:
    """Return whether batch data covered every expected map without errors."""
    if settings.get("errors"):
        return False
    maps = settings.get("maps")
    if not isinstance(maps, Sequence) or isinstance(maps, str | bytes | bytearray):
        return False
    mapped_entries = [entry for entry in maps if isinstance(entry, Mapping)]
    if not mapped_entries:
        return False
    target_entries: Sequence[Mapping[str, Any] | None]
    if expected_map_indices:
        mapped_by_index = {
            entry.get("idx"): entry
            for entry in mapped_entries
            if isinstance(entry.get("idx"), int)
            and not isinstance(entry.get("idx"), bool)
        }
        target_entries = [mapped_by_index.get(index) for index in expected_map_indices]
        if any(entry is None for entry in target_entries):
            return False
    else:
        target_entries = mapped_entries
    return all(
        isinstance(entry, Mapping)
        and not entry.get("error")
        and not entry.get("errors")
        and entry.get("mandatory_values_complete") is not False
        and mowing_preference_map_read_complete(entry)
        and bool(entry.get("preferences"))
        for entry in target_entries
    )


def _mowing_preference_refresh_read_complete(
    direct_preferences: Mapping[str, Any] | None,
    batch_preferences: Mapping[str, Any] | None,
    *,
    expected_map_indices: Sequence[int],
) -> bool:
    """Return whether every expected map has one complete current read."""
    if not expected_map_indices:
        expected_map_indices = _mowing_preference_map_indices(direct_preferences)
    if not expected_map_indices:
        return bool(
            (
                direct_preferences is not None
                and _direct_mowing_preferences_read_complete(direct_preferences)
            )
            or (
                batch_preferences is not None
                and _batch_mowing_preferences_read_complete(
                    batch_preferences,
                    expected_map_indices=(),
                )
            )
        )
    for map_index in expected_map_indices:
        direct_complete = _mowing_preference_payload_map_read_complete(
            direct_preferences,
            map_index=map_index,
            require_direct_mode=True,
        )
        batch_complete = _mowing_preference_payload_map_read_complete(
            batch_preferences,
            map_index=map_index,
            require_direct_mode=False,
        )
        if not (direct_complete or batch_complete):
            return False
        if not mowing_preference_optional_fallback_complete(
            direct_preferences,
            batch_preferences,
            map_index=map_index,
        ):
            return False
    return True


def _mowing_preference_map_indices(
    settings: Mapping[str, Any] | None,
) -> tuple[int, ...]:
    """Return valid unique map identities attempted by one preference read."""
    if settings is None:
        return ()
    maps = settings.get("maps")
    if not isinstance(maps, Sequence) or isinstance(maps, str | bytes | bytearray):
        return ()
    return tuple(
        sorted(
            {
                index
                for entry in maps
                if isinstance(entry, Mapping)
                and isinstance((index := entry.get("idx")), int)
                and not isinstance(index, bool)
                and index >= 0
            }
        )
    )


def _mowing_preferences_for_map_indices(
    preferences: Mapping[str, Any],
    map_indices: Sequence[int],
) -> dict[str, Any]:
    """Restrict preference evidence to authoritative created or fenced maps."""
    allowed_indices = set(map_indices)
    scoped = dict(preferences)
    raw_maps = preferences.get("maps")
    maps = (
        [
            dict(entry)
            for entry in raw_maps
            if isinstance(entry, Mapping) and entry.get("idx") in allowed_indices
        ]
        if isinstance(raw_maps, Sequence)
        and not isinstance(raw_maps, str | bytes | bytearray)
        else []
    )
    scoped["maps"] = maps
    scoped["available"] = bool(
        maps and any(entry.get("available") is not False for entry in maps)
    )
    raw_errors = preferences.get("errors")
    if isinstance(raw_errors, Sequence) and not isinstance(
        raw_errors,
        str | bytes | bytearray,
    ):
        scoped["errors"] = [
            error
            for error in raw_errors
            if not isinstance(error, Mapping)
            or error.get("idx") is None
            or error.get("idx") in allowed_indices
        ]
    return scoped


def _mowing_preference_payload_map_read_complete(
    settings: Mapping[str, Any] | None,
    *,
    map_index: int,
    require_direct_mode: bool,
) -> bool:
    """Return whether one source fully read the requested map."""
    if settings is None or not _mowing_preferences_read_succeeded(settings):
        return False
    raw_errors = settings.get("errors")
    if raw_errors and (
        not isinstance(raw_errors, Sequence)
        or isinstance(raw_errors, str | bytes | bytearray)
    ):
        return False
    for error in raw_errors or ():
        if not isinstance(error, Mapping):
            return False
        error_map_index = error.get("idx")
        if error_map_index is None or (
            error_map_index == map_index and error.get("area_id") is None
        ):
            return False
    maps = settings.get("maps")
    if not isinstance(maps, Sequence) or isinstance(maps, str | bytes | bytearray):
        return False
    target_map = next(
        (
            entry
            for entry in maps
            if isinstance(entry, Mapping) and entry.get("idx") == map_index
        ),
        None,
    )
    if (
        target_map is None
        or target_map.get("error")
        or target_map.get("errors")
        or (
            not target_map.get("preferences")
            and not (
                require_direct_mode
                and target_map.get("mode") == 1
                and target_map.get("mode_name") == "custom"
                and target_map.get("area_count") == 0
                and target_map.get("advertised_area_ids") == []
            )
        )
    ):
        return False
    if target_map.get("area_count") is not None and not (
        mowing_preference_map_read_complete(
            target_map,
            require_version_evidence=require_direct_mode,
        )
    ):
        return False
    if not require_direct_mode:
        return target_map.get("mandatory_values_complete") is not False
    mode = target_map.get("mode")
    return bool(
        isinstance(mode, int)
        and not isinstance(mode, bool)
        and mode in {0, 1}
        and target_map.get("mode_name") == {0: "global", 1: "custom"}[mode]
    )


class DreameLawnMowerCoordinator(
    DreameLawnMowerConnectivityMixin,
    DreameLawnMowerRefreshMixin,
    DataUpdateCoordinator[DreameLawnMowerSnapshot],
):
    """Manage mower state updates for a single config entry."""

    # Setup and the map camera attach these resources to this lifecycle owner.
    applied_entry_update: EntryUpdateSnapshot
    observation_checkpoint: ObservationCheckpoint
    task_history: TaskHistoryOwner
    managed_mowing: ManagedMowing | None = None
    mowing_automation: MowingAutomation | None = None
    video_lan_cache: DreameLawnMowerVideoLanCache
    video_provisioning_cache: DreameLawnMowerVideoProvisioningCache
    loaded_platforms: tuple[Platform, ...]
    map_restart_preview: RestartMapPreview | None

    def __init__(self, hass: HomeAssistant, entry: DreameLawnMowerConfigEntry) -> None:
        descriptor = DreameLawnMowerDescriptor(
            did=entry.data[CONF_DID],
            name=entry.data[CONF_NAME],
            model=entry.data[CONF_MODEL],
            display_model=display_name_for_model(entry.data[CONF_MODEL])
            or entry.data[CONF_MODEL],
            account_type=entry.data[CONF_ACCOUNT_TYPE],
            country=entry.data[CONF_COUNTRY],
            host=entry.data.get(CONF_HOST),
            mac=entry.data.get(CONF_MAC),
            token=entry.data.get(CONF_TOKEN),
        )
        self.client = DreameLawnMowerClient(
            username=entry.data[CONF_USERNAME],
            password=entry.data[CONF_PASSWORD],
            country=entry.data[CONF_COUNTRY],
            account_type=entry.data[CONF_ACCOUNT_TYPE],
            descriptor=descriptor,
            session=async_get_clientsession(hass),
        )
        self.entry = entry
        self.map_restart_preview = (
            RestartMapPreview(hass, entry.entry_id)
            if entry.options.get(CONF_MAP_RESTART_PREVIEW) else None
        )
        self.app_map_objects: dict[str, Any] | None = None
        self.app_maps: dict[str, Any] | None = None
        self.app_maps_refreshed_at: datetime | None = None
        self.app_maps_refresh_succeeded = False
        self.app_map_objects_refreshed_at: datetime | None = None
        self.batch_device_data: dict[str, Any] | None = None
        self.batch_device_data_refreshed_at: datetime | None = None
        self.firmware_update_support: DreameLawnMowerFirmwareUpdateSupport | None = None
        self.firmware_update_support_refreshed_at: datetime | None = None
        self.vector_map_details: dict[str, Any] | None = None
        self.vector_map_details_refreshed_at: datetime | None = None
        self.weather_protection: dict[str, Any] | None = None
        self.device_settings: dict[str, Any] | None = None
        self.weather_protection_refreshed_at: datetime | None = None
        self.maintenance_status: dict[str, Any] | None = None
        self.maintenance_status_refreshed_at: datetime | None = None
        self.voice_settings: dict[str, Any] | None = None
        self.voice_settings_refreshed_at: datetime | None = None
        self.work_log_totals: DreameLawnMowerWorkLogTotals | None = None
        self.work_log_totals_refreshed_at: datetime | None = None
        self.zone_mowing_sessions: ZoneMowingHistory | None = None
        self.zone_mowing_sessions_refreshed_at: datetime | None = None
        self.schedules: dict[str, Any] | None = None
        self.schedules_refreshed_at: datetime | None = None
        self._schedule_action_read_backoff = ScheduleActionReadBackoff()
        self._schedule_cache_generation = 0
        self._schedule_read_generation = 0
        self._published_schedule_read_generation = 0
        self._pending_schedule_plan_states: dict[
            tuple[int, int],
            tuple[int | None, bool],
        ] = {}
        self._pending_schedule_plan_state_contradictions: dict[
            tuple[int, int],
            int,
        ] = {}
        self._pending_schedule_status_versions: dict[int, tuple[int, int]] = {}
        self._pending_schedule_status_active_indices: set[int] = set()
        self._pending_schedule_uploads: dict[int, dict[str, Any]] = {}
        self._pending_schedule_upload_contradictions: dict[int, int] = {}
        self._pending_schedule_upload_active_indices: set[int] = set()
        self._batch_schedule_read_task: asyncio.Task[dict[str, Any]] | None = None
        self._batch_schedule_read_tasks: set[asyncio.Task[dict[str, Any]]] = set()
        self._batch_schedule_read_key: (
            tuple[int | None, bool, float | None] | None
        ) = None
        self._batch_schedule_read_completed_at: float | None = None
        self._schedule_write_lock = asyncio.Lock()
        self._preference_write_lock = asyncio.Lock()
        self._pending_preference_confirmations: list[PendingPreferenceConfirmation] = []
        self._preference_read_generation = 0
        self._published_preference_read_generation = 0
        self._published_preference_read_complete = False
        # Maps whose preferences were read after the last map switch. Others may
        # still describe the previous garden. None until a switch is announced.
        self._maps_with_current_preferences: set[int] | None = None
        self._active_preference_read_generations: set[int] = set()
        self._device_settings_write_lock = asyncio.Lock()
        self._device_refresh_lock = asyncio.Lock()
        self._device_snapshot_generation = 0
        self._published_device_snapshot_generation = 0
        self._device_snapshot_generations: dict[
            int,
            tuple[DreameLawnMowerSnapshot, int],
        ] = {}
        self._retained_device_snapshot_ids: set[int] = set()
        self.selected_mowing_action = "all_area"
        self.selected_map_index: int | None = None
        # Shared by the map cameras and the interactive map API.
        self.real_scene: RealSceneImage | None = None
        self._last_map_switch_event_at: float | None = None
        self._map_switch_inventory_pending_event: float | None = None
        self._map_switch_pending_event: float | None = None
        self._map_switch_previous_index: int | None = None
        self._map_switch_overlapping = False
        self._map_switch_settle_until = 0.0
        self.selected_contour_id: tuple[int, int] | None = None
        self.selected_zone_id: int | None = None
        self.selected_spot_id: int | None = None
        self.selected_maintenance_point_id: int | None = None
        self.bluetooth_connected: bool | None = None
        self.runtime_status_blob: DreameLawnMowerStatusBlob | None = None
        self.runtime_telemetry_cache = DreameLawnMowerRuntimeTelemetryCache()
        self._advertised_feature_capabilities: set[str] = set()
        self._observed_feature_capabilities: set[str] = set()
        self.diagnostic_events = DreameLawnMowerDiagnosticEventStore()
        self.mower_condition_history = MowerConditionHistory()
        self.scheduled_run_history = ScheduledRunHistory()
        self.video_diagnostics_provider: Callable[[], Mapping[str, Any]] | None = None
        self.performance = DreameLawnMowerPerformanceTracker()
        self.last_batch_device_data_probe_result: dict[str, Any] | None = None
        self.last_map_probe_result: dict[str, Any] | None = None
        self.last_preference_probe_result: dict[str, Any] | None = None
        self.last_preference_write_result: dict[str, Any] | None = None
        self.last_schedule_probe_result: dict[str, Any] | None = None
        self.last_schedule_write_result: dict[str, Any] | None = None
        self.last_task_status_probe_result: dict[str, Any] | None = None
        self.last_weather_probe_result: dict[str, Any] | None = None
        self.last_maintenance_reset_result: dict[str, Any] | None = None
        self._client_update_task: asyncio.Task[None] | None = None
        self._client_update_pending = False
        self._last_device_settings_event_at: float | None = None
        self._last_mowing_preferences_event_at: float | None = None
        self._metadata_refresh_task: asyncio.Task[None] | None = None
        self._zone_history_refresh_task: asyncio.Task[None] | None = None
        self._zone_history_mission_baseline: frozenset[str] | None = None
        self._last_mission_active: bool | None = None
        self._zone_history_force_next = False
        self._zone_history_wake: asyncio.Event | None = None
        self._metadata_shutdown_close_task: asyncio.Task[None] | None = None
        self._client_close_task: asyncio.Task[None] | None = None
        self._metadata_refresh_semaphore = asyncio.Semaphore(
            METADATA_REFRESH_CONCURRENCY
        )
        self._metadata_refresh_pending = False
        self._metadata_refresh_publish = True
        self._runtime_map_identity_verified = False
        self._runtime_map_identity_lock = asyncio.Lock()
        self._runtime_map_index_refreshed_at: datetime | None = None
        self._runtime_active_map_index: int | None = None
        self.client.runtime_map_identity_expires_at = None
        self._defer_active_runtime_during_setup = False
        self._foreground_refresh_count = 0
        self._metadata_refresh_count = 0
        self._shutting_down = False
        self._home_assistant_stopping = False
        self._base_shutdown_complete = False
        self._owned_tasks_shutdown_lock = asyncio.Lock()
        self._initialize_connectivity_recovery()

        super().__init__(
            hass,
            logger=_LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=entry.options.get(
                    CONF_SCAN_INTERVAL,
                    DEFAULT_SCAN_INTERVAL_SECONDS,
                )
            ),
        )
        self.client.set_update_callback(self._handle_client_update)

    async def async_refresh_video_safety_state(self) -> DreameLawnMowerSnapshot:
        """Refresh only authoritative mower state before enabling live video.

        Video startup must not wait for maps, schedules, runtime tracks, or
        background metadata.  The shared lock still serializes the underlying
        cloud owner with the normal coordinator refresh.
        """
        for _attempt in range(2):
            async with self._device_refresh_lock:
                try:
                    snapshot = await self.client.async_refresh_video_safety_snapshot()
                except Exception as err:
                    self._record_connectivity_failure(err)
                    raise
                if not getattr(snapshot, "available", True):
                    self._record_connectivity_failure("Mower is temporarily offline.")
                    return snapshot
                self._record_device_snapshot(snapshot)
                if self._device_snapshot_is_stale(snapshot):
                    continue
                self._record_connectivity_success(snapshot)
                self.async_set_updated_data(snapshot)
                return snapshot
        raise RuntimeError("Mower state changed during video safety refresh.")

    def _record_device_snapshot(
        self,
        snapshot: DreameLawnMowerSnapshot,
        *,
        retain: bool = False,
    ) -> None:
        """Assign fetch order so slow hydration cannot publish stale state."""
        observe_map_switch(self, snapshot)
        self._device_snapshot_generation = (
            getattr(self, "_device_snapshot_generation", 0) + 1
        )
        if not hasattr(self, "_device_snapshot_generations"):
            self._device_snapshot_generations = {}
        snapshot_id = id(snapshot)
        self._device_snapshot_generations[snapshot_id] = (
            snapshot,
            self._device_snapshot_generation,
        )
        if not hasattr(self, "_retained_device_snapshot_ids"):
            self._retained_device_snapshot_ids = set()
        if retain:
            self._retained_device_snapshot_ids.add(snapshot_id)
        while (
            len(self._device_snapshot_generations) > DEVICE_SNAPSHOT_GENERATION_HISTORY
        ):
            evictable = (
                snapshot_id
                for snapshot_id in self._device_snapshot_generations
                if snapshot_id not in self._retained_device_snapshot_ids
            )
            oldest = min(
                evictable,
                key=lambda snapshot_id: self._device_snapshot_generations[snapshot_id][
                    1
                ],
                default=None,
            )
            if oldest is None:
                break
            self._device_snapshot_generations.pop(oldest)

    def _release_device_snapshot(self, snapshot: DreameLawnMowerSnapshot) -> None:
        """Allow a hydrated snapshot record to be evicted by a later fetch."""
        retained = getattr(self, "_retained_device_snapshot_ids", None)
        if retained is not None:
            retained.discard(id(snapshot))

    def async_set_updated_data(self, data: DreameLawnMowerSnapshot) -> None:
        """Publish fetched snapshots only while they remain the newest."""
        if self._device_snapshot_is_stale(data):
            return
        self._retain_feature_capability_evidence(data)
        generations = getattr(self, "_device_snapshot_generations", None)
        recorded = generations.get(id(data)) if generations else None
        generation = (
            recorded[1] if recorded is not None and recorded[0] is data else None
        )
        if generation is not None:
            self._published_device_snapshot_generation = generation
        if getattr(data, "available", True):
            mission_active = self._observe_runtime_mission_boundary(data)
            self._observe_mission_end(mission_active)
            # Push updates reset Home Assistant's polling interval, so a docked,
            # charging mower could starve the metadata refresh that normally
            # schedules history. Let any published snapshot catch up instead.
            if self._zone_history_due():
                self._schedule_zone_history_refresh()
        else:
            observe_mowing_time(self, data, None)
            task_history = getattr(self, "task_history", None)
            if task_history is not None:
                task_history.observe(data, None)
        history = getattr(self, "mower_condition_history", None)
        if history is not None:
            changed = history.observe(data)
            checkpoint = getattr(self, "observation_checkpoint", None)
            if changed and checkpoint is not None:
                checkpoint.async_schedule_save(urgent=True)
        super().async_set_updated_data(data)

    def _observe_mission_end(self, mission_active: bool | None) -> None:
        """Read the session history as soon as a mission ends.

        A charging pause keeps the mission active, so only a real end (finished,
        cancelled or stopped) schedules the follow-up read.
        """
        if mission_active is None:
            return
        previous = getattr(self, "_last_mission_active", None)
        self._last_mission_active = mission_active
        if previous is True and mission_active is False:
            self._schedule_zone_history_refresh(mission_ended=True)

    def _zone_history_due(self) -> bool:
        """Return whether hydrated zone history has outlived its interval."""
        history = getattr(self, "zone_mowing_sessions", None)
        refreshed_at = getattr(self, "zone_mowing_sessions_refreshed_at", None)
        if history is None or refreshed_at is None:
            return False
        interval = (
            ZONE_MOWING_HISTORY_REFRESH_INTERVAL
            if history.complete else timedelta(seconds=30)
        )
        return bool(datetime.now(UTC) - refreshed_at >= interval)

    def _observe_runtime_mission_boundary(
        self,
        snapshot: DreameLawnMowerSnapshot,
    ) -> bool | None:
        """Apply one authoritative snapshot to the integration-owned cache."""
        runtime_active = runtime_tracking_active(snapshot)
        cache = getattr(self, "runtime_telemetry_cache", None)
        session_started_at = runtime_mission_session_started_at(cache)
        session_identity = runtime_mission_cached_session_identity(cache)
        mission_active = runtime_mission_session_active(
            snapshot,
            tracking_active=runtime_active,
            session_started_at=session_started_at,
            session_identity=session_identity,
        )
        observe_runtime_session_state(
            cache,
            active_session=mission_active,
            completion_confirmed=runtime_mission_completion_confirmed(
                snapshot,
                tracking_active=mission_active,
                session_started_at=session_started_at,
                session_identity=session_identity,
            ),
            completion_rejected=runtime_mission_completion_rejected(
                snapshot,
                session_started_at=session_started_at,
                session_identity=session_identity,
            ),
            new_session=runtime_mission_new_session(snapshot),
            new_session_event_at=runtime_mission_session_event_at(
                snapshot,
                active_session=mission_active,
            ),
            new_session_evidence=runtime_mission_new_session_evidence(snapshot),
            session_identity=runtime_mission_session_identity(
                snapshot,
                session_started_at=session_started_at,
                cached_session_identity=session_identity,
            ),
        )
        observe_mowing_time(self, snapshot, mission_active)
        history = getattr(self, "task_history", None)
        if history is not None:
            history.observe(snapshot, mission_active)
        return mission_active

    def _retain_feature_capability_evidence(
        self,
        snapshot: DreameLawnMowerSnapshot | None = None,
    ) -> None:
        """Keep positive support evidence across sparse metadata refreshes."""
        advertised = getattr(self, "_advertised_feature_capabilities", None)
        if advertised is None:
            advertised = self._advertised_feature_capabilities = set()
        observed = getattr(self, "_observed_feature_capabilities", None)
        if observed is None:
            observed = self._observed_feature_capabilities = set()
        for feature in (FEATURE_LIVE_VIDEO, FEATURE_POINT_CLOUD):
            if snapshot_advertises_feature(snapshot, feature):
                advertised.add(feature)
        if self._persisted_video_route_available():
            observed.add(FEATURE_LIVE_VIDEO)

    def _persisted_video_route_available(self) -> bool:
        """Return whether a health-verified persisted video route is loaded."""
        lan_cache = getattr(self, "video_lan_cache", None)
        provisioning_cache = getattr(self, "video_provisioning_cache", None)
        return bool(
            (
                lan_cache is not None
                and lan_cache.inputs is not None
                and lan_cache.endpoint is not None
            )
            or (
                provisioning_cache is not None
                and provisioning_cache.inputs is not None
                and provisioning_cache.device_config is not None
            )
        )

    def record_feature_capability_observed(self, feature: str) -> None:
        """Retain runtime proof and publish newly observed support on the HA loop."""
        observed = getattr(self, "_observed_feature_capabilities", None)
        if observed is None:
            observed = self._observed_feature_capabilities = set()
        if feature not in observed:
            observed.add(feature)
            self.async_update_listeners()

    def feature_capability_evidence(self) -> tuple[frozenset[str], frozenset[str]]:
        """Return observed and advertised capability evidence."""
        self._retain_feature_capability_evidence(self.data)
        return (
            frozenset(self._observed_feature_capabilities),
            frozenset(self._advertised_feature_capabilities),
        )

    def _device_snapshot_is_stale(self, snapshot: DreameLawnMowerSnapshot) -> bool:
        """Return whether a newer device snapshot has already been fetched."""
        generations = getattr(self, "_device_snapshot_generations", None)
        recorded = generations.get(id(snapshot)) if generations else None
        if recorded is None or recorded[0] is not snapshot:
            return False
        generation = recorded[1]
        newest_fetched = getattr(self, "_device_snapshot_generation", 0)
        published = getattr(self, "_published_device_snapshot_generation", 0)
        newest_generation = max(newest_fetched, published)
        if generation >= newest_generation:
            return False
        _LOGGER.debug(
            "Ignoring stale mower snapshot generation %s after generation %s",
            generation,
            newest_generation,
        )
        return True

    def _handle_client_update(self) -> None:
        """Bridge device-thread MQTT updates onto the Home Assistant loop."""
        if self._shutting_down:
            return
        self.hass.loop.call_soon_threadsafe(self._schedule_client_update)

    def _schedule_client_update(self) -> None:
        """Coalesce device callbacks while one cached-state update is running."""
        if self._shutting_down:
            return
        if self._client_update_task is not None:
            self._client_update_pending = True
            return
        self._client_update_pending = False
        self._client_update_task = self.hass.async_create_task(
            self._async_process_client_update(),
            f"{DOMAIN}-realtime-update",
        )

    async def _async_process_client_update(self) -> None:
        """Publish cached MQTT state without waiting for the polling interval."""
        snapshot: DreameLawnMowerSnapshot | None = None
        try:
            # Collapse a burst of property callbacks into the newest device state.
            await asyncio.sleep(0)
            if not hasattr(self, "_device_refresh_lock"):
                self._device_refresh_lock = asyncio.Lock()
            async with self._device_refresh_lock:
                snapshot = await self.client.async_get_cached_snapshot()
                if getattr(self, "_shutting_down", False):
                    return
                if not snapshot.available:
                    retained = self._record_connectivity_failure(
                        "Realtime mower connection was interrupted."
                    )
                    if retained is not None:
                        self.async_update_listeners()
                        return
                self._record_device_snapshot(snapshot, retain=True)
            if self._device_snapshot_is_stale(snapshot):
                return
            if not snapshot.available:
                self.runtime_status_blob = None
                self.client.update_runtime_live_tracking(None, active=False)
                self.async_set_updated_data(snapshot)
                return
            runtime_active = runtime_tracking_active(snapshot)
            observed_mission_generation = runtime_mission_session_generation(
                self.runtime_telemetry_cache
            )
            session_started_at = runtime_mission_session_started_at(
                self.runtime_telemetry_cache
            )
            session_identity = runtime_mission_cached_session_identity(
                self.runtime_telemetry_cache
            )
            mission_active = runtime_mission_session_active(
                snapshot,
                tracking_active=runtime_active,
                session_started_at=session_started_at,
                session_identity=session_identity,
            )
            self._expire_runtime_map_identity()
            runtime_map_index = (
                self._runtime_map_index()
                if not runtime_active
                or getattr(self, "_runtime_map_identity_verified", False)
                else None
            )
            identity_generation = getattr(self, "_runtime_map_identity_generation", 0)
            runtime_status_blob: DreameLawnMowerStatusBlob | None = None
            runtime_status_error: Exception | None = None
            try:
                runtime_status_blob = await self.client.async_get_runtime_status_blob(
                    refresh=False,
                    include_cloud=False,
                )
            except Exception as err:  # noqa: BLE001 - best-effort MQTT metadata
                runtime_status_error = err

            bluetooth_connected: bool | None = None
            bluetooth_error: Exception | None = None
            try:
                bluetooth_connected = await self.client.async_get_bluetooth_connected(
                    refresh=False,
                    include_cloud=False,
                )
            except Exception as err:  # noqa: BLE001 - best-effort MQTT metadata
                bluetooth_error = err

            # Both optional reads can yield while a newer authoritative fetch
            # publishes. Commit no runtime or Bluetooth side effects until the
            # cached snapshot is still current after every await.
            if identity_generation != getattr(
                self, "_runtime_map_identity_generation", 0
            ):
                return
            if self._device_snapshot_is_stale(snapshot) or (
                observed_mission_generation is not None
                and runtime_mission_session_generation(self.runtime_telemetry_cache)
                != observed_mission_generation
            ):
                return

            self._expire_runtime_map_identity()
            if runtime_active and not self._runtime_map_identity_is_fresh():
                runtime_map_index = None
            self._observe_runtime_mission_boundary(snapshot)
            if runtime_status_error is None:
                try:
                    self.runtime_status_blob = runtime_status_blob
                    self.runtime_telemetry_cache.update(
                        self.runtime_status_blob,
                        allow_zero=runtime_active,
                        active_session=mission_active,
                        completion_confirmed=runtime_mission_completion_confirmed(
                            snapshot,
                            tracking_active=mission_active,
                            session_started_at=session_started_at,
                            session_identity=session_identity,
                        ),
                        completion_rejected=runtime_mission_completion_rejected(
                            snapshot,
                            session_started_at=session_started_at,
                            session_identity=session_identity,
                        ),
                        new_session=runtime_mission_new_session(snapshot),
                        new_session_event_at=runtime_mission_session_event_at(
                            snapshot,
                            active_session=mission_active,
                        ),
                        new_session_evidence=runtime_mission_new_session_evidence(
                            snapshot
                        ),
                        session_identity=runtime_mission_session_identity(
                            snapshot,
                            session_started_at=session_started_at,
                            cached_session_identity=session_identity,
                        ),
                    )
                    self.client.update_runtime_live_tracking(
                        self.runtime_status_blob,
                        active=runtime_active,
                        map_index=runtime_map_index,
                        mission_generation=runtime_mission_session_generation(
                            self.runtime_telemetry_cache
                        ),
                    )
                except Exception as err:  # noqa: BLE001 - best-effort MQTT metadata
                    runtime_status_error = err
            if runtime_status_error is not None:
                _LOGGER.debug(
                    "Failed to process realtime status blob: %s",
                    runtime_status_error,
                )
                self.runtime_status_blob = None
                self.client.update_runtime_live_tracking(
                    None,
                    active=runtime_active,
                    map_index=runtime_map_index,
                    mission_generation=runtime_mission_session_generation(
                        self.runtime_telemetry_cache
                    ),
                )

            if bluetooth_error is None:
                self.bluetooth_connected = bluetooth_connected
            else:
                _LOGGER.debug(
                    "Failed to process realtime Bluetooth state: %s",
                    bluetooth_error,
                )
            self.async_set_updated_data(snapshot)
            if (
                runtime_active
                and (
                    not getattr(self, "_runtime_map_identity_verified", False)
                    or self._runtime_map_identity_renewal_due()
                )
            ) or getattr(self, "_map_switch_inventory_pending_event", None) is not None:
                # Push updates reset HA's polling interval. Acquire missing map
                # identity, or renew it before it lapses, through the existing
                # coalesced background owner.
                self._schedule_metadata_refresh(refresh_map_and_runtime=True)
            settings_event_at = getattr(snapshot, "device_settings_event_at", None)
            preferences_event_at = getattr(
                snapshot,
                "mowing_preferences_event_at",
                None,
            )
            settings_changed = (
                settings_event_at is not None
                and settings_event_at != self._last_device_settings_event_at
            )
            preferences_changed = (
                preferences_event_at is not None
                and preferences_event_at
                != getattr(self, "_last_mowing_preferences_event_at", None)
            )
            if settings_changed or preferences_changed:
                # These announcements identify the changed record, but the
                # mower may publish them just before its read model catches up.
                await asyncio.sleep(1)
            if settings_changed:
                refreshed = await self.async_refresh_device_settings(
                    force=True,
                    source="device_settings_realtime",
                )
                if refreshed is not None:
                    self._last_device_settings_event_at = settings_event_at
                    self.async_update_listeners()
            if preferences_changed:
                refreshed = await self.async_refresh_mowing_preferences(
                    source="mowing_preferences_realtime",
                )
                if refreshed is not None:
                    self._last_mowing_preferences_event_at = preferences_event_at
                    self.async_update_listeners()
        except Exception as err:  # noqa: BLE001 - callback must not escape HA task
            _LOGGER.debug("Failed to process cached mower update: %s", err)
        finally:
            if snapshot is not None:
                self._release_device_snapshot(snapshot)
            self._client_update_task = None
            if getattr(self, "_client_update_pending", False) and not getattr(
                self, "_shutting_down", False
            ):
                self._client_update_pending = False
                self._schedule_client_update()

    async def async_refresh_schedules(
        self,
        *,
        force: bool = False,
    ) -> dict[str, Any] | None:
        """Refresh schedules through the fast batch path with app fallback."""
        if not await async_prepare_map_switch_metadata(self):
            return self.schedules
        now = datetime.now(UTC)
        refresh_generation = getattr(self, "_schedule_cache_generation", 0)
        if (
            not force
            and self.schedules is not None
            and self.schedules_refreshed_at is not None
            and now - self.schedules_refreshed_at < SCHEDULE_REFRESH_INTERVAL
        ):
            return self.schedules

        request_app_maps = getattr(self, "app_maps", None)
        request_map_indices = _app_map_index_hints(request_app_maps)
        request_map_hints_authoritative = _app_map_hints_are_authoritative(
            request_app_maps,
            refresh_succeeded=getattr(
                self,
                "app_maps_refresh_succeeded",
                False,
            ),
        )
        request_schedule_indices = [-1, *request_map_indices]
        if not request_map_hints_authoritative:
            # A partial or malformed MAPL result cannot exclude the other
            # likely writable slot. Keep discovery bounded without issuing a
            # second MAPL request inside the schedule action read.
            for fallback_index in (0, 1):
                if fallback_index not in request_schedule_indices:
                    request_schedule_indices.append(fallback_index)

        action_backoff = getattr(self, "_schedule_action_read_backoff", None)
        if not isinstance(action_backoff, ScheduleActionReadBackoff):
            action_backoff = ScheduleActionReadBackoff()
            self._schedule_action_read_backoff = action_backoff
        attempt_action_read = action_backoff.permits(now, force=force)
        action_read_generation: int | None = None
        action_read_succeeded = False
        payload: Mapping[str, Any] = {
            "source": "app_action_schedule",
            "available": False,
            "schedules": [],
            "errors": [],
        }
        if attempt_action_read:
            action_read_generation = self._begin_schedule_read()
            try:
                payload = await self.client.async_get_app_schedules(
                    include_current_task=False,
                    map_indices=request_schedule_indices,
                )
            except Exception as err:  # noqa: BLE001 - optional cloud capability
                if not self._schedule_refresh_is_current(refresh_generation):
                    return self.schedules
                action_backoff.record_result(
                    now,
                    succeeded=False,
                    generation=action_read_generation,
                )
                _LOGGER.debug("Failed to refresh mower schedules: %s", err)
                if force:
                    raise
            else:
                if not self._schedule_refresh_is_current(refresh_generation):
                    return self.schedules
                action_read_succeeded = schedule_payload_has_usable_data(payload)
                action_backoff.record_result(
                    now,
                    succeeded=action_read_succeeded,
                    generation=action_read_generation,
                )
                if action_read_succeeded and not self._schedule_read_can_publish(
                    action_read_generation
                ):
                    return self.schedules
        app_maps = getattr(self, "app_maps", None)
        known_map_indices = _app_map_index_hints(app_maps)
        map_hints_authoritative = _app_map_hints_are_authoritative(
            app_maps,
            refresh_succeeded=getattr(
                self,
                "app_maps_refresh_succeeded",
                False,
            ),
        )
        map_index_hint = self._schedule_map_index_hint()
        expected_indices = _schedule_expected_indices(
            self.schedules,
            payload,
            known_map_indices,
            map_hints_authoritative=map_hints_authoritative,
        )
        if attempt_action_read:
            self.schedules = merge_app_schedule_payload(
                self.schedules,
                payload,
                expected_indices=expected_indices,
                prune_unexpected_indices=map_hints_authoritative,
            )
        if action_read_succeeded and action_read_generation is not None:
            self._record_schedule_read_publication(action_read_generation)
        if map_hints_authoritative:
            self._prune_pending_schedule_writes(known_map_indices)
        if attempt_action_read:
            self._acknowledge_pending_schedule_plan_states(payload)
            self._acknowledge_pending_schedule_uploads(payload)
        self._apply_pending_schedule_plan_states()
        self._apply_pending_schedule_uploads()
        action_read_indices = _usable_schedule_indices(payload)
        action_read_complete = set(expected_indices).issubset(action_read_indices)
        allow_unknown_batch_slot = not (
            map_hints_authoritative and action_read_complete
        )
        batch_read_succeeded = False
        try:
            batch_read_generation = self._begin_schedule_read()
            batch_payload = await self._async_get_shared_batch_schedules(
                map_index_hint=map_index_hint,
                force=force,
            )
        except Exception as err:  # noqa: BLE001 - optional cloud capability
            _LOGGER.debug("Failed to recover batch mower schedules: %s", err)
        else:
            if not self._schedule_refresh_is_current(refresh_generation):
                return self.schedules
            latest_app_maps = getattr(self, "app_maps", None)
            latest_map_indices = _app_map_index_hints(latest_app_maps)
            latest_map_hints_authoritative = _app_map_hints_are_authoritative(
                latest_app_maps,
                refresh_succeeded=getattr(
                    self,
                    "app_maps_refresh_succeeded",
                    False,
                ),
            )
            latest_map_index_hint = self._schedule_map_index_hint()
            if latest_map_index_hint != map_index_hint:
                self._invalidate_schedule_map_hint()
                batch_payload = _discard_stale_batch_schedule(batch_payload)
            latest_expected_indices = _schedule_expected_indices(
                self.schedules,
                payload,
                latest_map_indices,
                map_hints_authoritative=latest_map_hints_authoritative,
            )
            if (
                latest_expected_indices != expected_indices
                or latest_map_hints_authoritative != map_hints_authoritative
            ):
                known_map_indices = latest_map_indices
                map_hints_authoritative = latest_map_hints_authoritative
                expected_indices = latest_expected_indices
                if attempt_action_read:
                    self.schedules = merge_app_schedule_payload(
                        self.schedules,
                        payload,
                        expected_indices=expected_indices,
                        prune_unexpected_indices=map_hints_authoritative,
                    )
                if map_hints_authoritative:
                    self._prune_pending_schedule_writes(known_map_indices)
                action_read_complete = set(expected_indices).issubset(
                    action_read_indices
                )
                allow_unknown_batch_slot = not (
                    map_hints_authoritative and action_read_complete
                )
            allowed_batch_hint_indices = (
                [map_index_hint]
                if (
                    allow_unknown_batch_slot
                    and map_hints_authoritative
                    and map_index_hint in known_map_indices
                )
                else None
            )
            batch_read_succeeded = self._cache_batch_schedules(
                batch_payload,
                now=now,
                allow_incomplete=allow_unknown_batch_slot,
                allowed_hint_indices=allowed_batch_hint_indices,
                read_generation=batch_read_generation,
                preserve_indices=action_read_indices,
            )
        if not self._schedule_refresh_is_current(refresh_generation):
            return self.schedules
        select_table_schedule_for_map(
            self.schedules, self._schedule_map_index_hint(),
        )
        if (
            action_read_succeeded
            and not batch_read_succeeded
            and not _schedule_payload_has_active_selection(self.schedules)
            and isinstance(self.schedules, dict)
        ):
            # Without SCHDT or a batch version, the normal calendar cannot
            # safely choose one slot. Keep the decoded schedules for the
            # diagnostic all-schedules view without presenting them as active.
            self.schedules["active_selection_available"] = False
        action_read_confirms_active_schedule = (
            action_read_succeeded
            and isinstance(self.schedules, Mapping)
            and (
                self.schedules.get("active_selection_available") is False
                or self.schedules.get("active_schedule_index") in action_read_indices
            )
        )
        if action_read_confirms_active_schedule or batch_read_succeeded:
            self.schedules_refreshed_at = now
        return self.schedules

    def _cache_batch_schedules(
        self,
        payload: Mapping[str, Any],
        *,
        now: datetime,
        allow_incomplete: bool = False,
        allowed_hint_indices: Sequence[int] | None = None,
        read_generation: int | None = None,
        preserve_indices: Sequence[int] = (),
    ) -> bool:
        """Merge one fast effective-schedule read into the app schedule cache."""
        if read_generation is not None and not self._schedule_read_can_publish(
            read_generation
        ):
            return False
        known_map_indices = _app_map_index_hints(getattr(self, "app_maps", None))
        if not isinstance(self.schedules, Mapping) or (
            not allow_incomplete
            and not self._has_complete_schedule_cache(known_map_indices)
        ):
            return False
        normalized = merge_batch_schedule_payload(
            self.schedules,
            payload,
            captured_at=now,
            allow_unknown_slot=allow_incomplete,
            allowed_hint_indices=(
                allowed_hint_indices
                if allowed_hint_indices is not None
                else ([] if allow_incomplete else [-1, *known_map_indices])
            ),
            preserve_indices=[
                *preserve_indices,
                *(
                    schedule["idx"]
                    for schedule in self.schedules.get("schedules", [])
                    if isinstance(schedule, Mapping)
                    and schedule.get("protocol") == "document"
                    and schedule.get("read_status") == "complete"
                    and type(schedule.get("idx")) is int
                ),
            ],
            confirmed_version_indices=list(
                getattr(self, "_pending_schedule_status_versions", {})
            ),
            confirmed_active_indices=list(
                getattr(self, "_pending_schedule_status_active_indices", set())
            ),
        )
        if normalized is None:
            version = batch_schedule_version(payload)
            active_index = self.schedules.get("active_schedule_index")
            active_is_table = any(
                isinstance(schedule, Mapping)
                and schedule.get("idx") == active_index
                and schedule.get("protocol") == "tables"
                for schedule in self.schedules.get("schedules", [])
            )
            if (
                version is not None
                and version != self.schedules.get("active_schedule_version")
                and not active_is_table
            ):
                # Preserve native plan content, but do not present its old
                # selection as current after valid batch evidence contradicts it.
                self.schedules = {
                    **self.schedules, "active_selection_available": False,
                }
            return False
        status_versions = getattr(self, "_pending_schedule_status_versions", {})
        pending_states = getattr(self, "_pending_schedule_plan_states", {})
        for map_index, (version, contradictions) in tuple(status_versions.items()):
            # Batch convergence alone cannot retire the write guard. Native
            # readback must clear every acknowledged flag without a conflicting
            # checksum; repeated native contradictions have their own bound.
            if contradictions or any(key[0] == map_index for key in pending_states):
                continue
            if any(
                isinstance(schedule, Mapping)
                and schedule.get("idx") == map_index
                and schedule.get("version") == version
                for schedule in normalized.get("schedules", [])
            ) and (
                normalized.get("active_schedule_version") == version
                and normalized.get("active_schedule_index") == map_index
            ):
                self._clear_pending_schedule_status_version(map_index)
        self.schedules = normalized
        self.schedules_refreshed_at = now
        if read_generation is not None:
            self._record_schedule_read_publication(read_generation)
        self._apply_pending_schedule_plan_states()
        self._apply_pending_schedule_uploads()
        return True

    def _has_complete_schedule_cache(
        self,
        known_map_indices: Sequence[int],
    ) -> bool:
        """Return whether default and every known physical map are represented."""
        return has_complete_schedule_cache(self.schedules, known_map_indices)

    def _clear_pending_schedule_status_version(self, map_index: int) -> None:
        """Retire an acknowledgement's checksum and active-slot binding together."""
        getattr(self, "_pending_schedule_status_versions", {}).pop(map_index, None)
        getattr(self, "_pending_schedule_status_active_indices", set()).discard(
            map_index
        )

    def _schedule_refresh_is_current(self, generation: int) -> bool:
        """Return whether a schedule read predates no confirmed write."""
        return generation == getattr(self, "_schedule_cache_generation", 0)

    def _begin_schedule_read(self) -> int:
        """Return an ordering token for one schedule request."""
        generation = getattr(self, "_schedule_read_generation", 0) + 1
        self._schedule_read_generation = generation
        return generation

    def _schedule_read_can_publish(self, generation: int) -> bool:
        """Return whether no newer schedule request has published."""
        return generation >= getattr(
            self,
            "_published_schedule_read_generation",
            0,
        )

    def _record_schedule_read_publication(self, generation: int) -> None:
        """Record the newest schedule request allowed to publish."""
        self._published_schedule_read_generation = generation

    def _invalidate_inflight_schedule_refreshes(self) -> None:
        """Prevent reads started before a confirmed write from publishing."""
        self._schedule_cache_generation = (
            getattr(self, "_schedule_cache_generation", 0) + 1
        )

    async def async_set_schedule_plan_enabled(
        self,
        *,
        map_index: int,
        plan_id: int,
        enabled: bool,
    ) -> dict[str, Any]:
        """Write one schedule plan and reconcile every schedule consumer."""
        async with self._schedule_write_lock:
            try:
                result = await self.client.async_set_app_schedule_plan_enabled(
                    map_index=map_index,
                    plan_id=plan_id,
                    enabled=enabled,
                    execute=True,
                    confirm_write=True,
                )
            except DreameLawnMowerConnectionError as err:
                raise HomeAssistantError(str(err)) from err
            self.last_schedule_write_result = result
            self._invalidate_inflight_schedule_refreshes()
            # A later status ACK supersedes any earlier full-document overlay.
            getattr(self, "_pending_schedule_uploads", {}).pop(map_index, None)
            getattr(self, "_pending_schedule_upload_contradictions", {}).pop(
                map_index, None
            )
            getattr(self, "_pending_schedule_upload_active_indices", set()).discard(
                map_index
            )
            schedule_version = _schedule_write_version(result)
            previous_version = _schedule_write_version(result.get("schedule") or {})
            status_versions = getattr(self, "_pending_schedule_status_versions", None)
            if status_versions is None:
                status_versions = {}
                self._pending_schedule_status_versions = status_versions
            active_indices = getattr(
                self, "_pending_schedule_status_active_indices", None
            )
            if active_indices is None:
                active_indices = set()
                self._pending_schedule_status_active_indices = active_indices
            if (
                schedule_version is not None
                and previous_version is not None
                and schedule_version != previous_version
            ):
                status_versions[map_index] = (schedule_version, 0)
                if (
                    isinstance(self.schedules, Mapping)
                    and self.schedules.get("active_schedule_index") == map_index
                ):
                    active_indices.add(map_index)
            else:
                self._clear_pending_schedule_status_version(map_index)
            pending_states = getattr(self, "_pending_schedule_plan_states", None)
            if pending_states is None:
                pending_states = {}
                self._pending_schedule_plan_states = pending_states
            plan_states = {
                state["plan_id"]: state["enabled"]
                for state in result.get("acknowledged_plan_states", [])
                if isinstance(state, Mapping)
                and type(state.get("plan_id")) is int
                and isinstance(state.get("enabled"), bool)
            }
            if plan_states:
                # The status command acknowledges the complete flag vector.
                # Older per-plan ACKs no longer describe this document.
                for key in tuple(pending_states):
                    if key[0] == map_index:
                        pending_states.pop(key)
                for acknowledged_id, acknowledged_enabled in plan_states.items():
                    pending_states[(map_index, acknowledged_id)] = (
                        schedule_version, acknowledged_enabled
                    )
            pending_states[(map_index, plan_id)] = (
                schedule_version,
                bool(enabled),
            )
            pending_contradictions = getattr(
                self,
                "_pending_schedule_plan_state_contradictions",
                None,
            )
            if pending_contradictions is None:
                pending_contradictions = {}
                self._pending_schedule_plan_state_contradictions = (
                    pending_contradictions
                )
            for key in tuple(pending_contradictions):
                if key[0] == map_index:
                    pending_contradictions.pop(key)
            confirmed_schedule = result.get("confirmed_schedule")
            if result.get("confirmed") and isinstance(confirmed_schedule, Mapping):
                self.schedules = merge_app_schedule_payload(
                    self.schedules,
                    {"schedules": [confirmed_schedule]},
                    expected_indices=[map_index],
                    partial_refresh=True,
                )
                for confirmed_plan in confirmed_schedule.get("plans", []):
                    key = (map_index, confirmed_plan["plan_id"])
                    pending_states[key] = (None, bool(confirmed_plan["enabled"]))
                    pending_contradictions.pop(key, None)
            self._reconcile_cached_schedule_plan_enabled(
                map_index=map_index,
                plan_id=plan_id,
                enabled=enabled,
                schedule_version=schedule_version,
                previous_version=previous_version,
                plan_states=plan_states,
            )
            try:
                await self.async_refresh_schedules(force=True)
            finally:
                # The confirmed write is reflected immediately even when the
                # follow-up cloud read cannot verify it yet.
                self.async_update_listeners()
            return result

    def _reconcile_cached_schedule_plan_enabled(
        self,
        *,
        map_index: int,
        plan_id: int,
        enabled: bool,
        schedule_version: int | None = None,
        previous_version: int | None = None,
        plan_states: Mapping[int, bool] | None = None,
    ) -> None:
        """Apply a confirmed schedule write to the shared cache."""
        if not isinstance(self.schedules, dict):
            return
        schedules = self.schedules.get("schedules")
        if not isinstance(schedules, list):
            return
        source_version = (
            previous_version if previous_version is not None else schedule_version
        )
        matching_numeric_indices = {
            schedule.get("idx")
            for schedule in schedules
            if isinstance(schedule, Mapping)
            and schedule.get("version") == source_version
            and isinstance(schedule.get("idx"), int)
            and not isinstance(schedule.get("idx"), bool)
        }
        unknown_slot_is_unambiguous = (
            not matching_numeric_indices or matching_numeric_indices == {map_index}
        )
        for schedule in schedules:
            if not isinstance(schedule, dict) or not (
                schedule.get("idx") == map_index
                or (
                    schedule_version is not None
                    and schedule.get("idx") is None
                    and schedule.get("version") == source_version
                    and unknown_slot_is_unambiguous
                )
            ):
                continue
            plans = schedule.get("plans")
            if not isinstance(plans, list):
                return
            if plan_states:
                for plan in plans:
                    if isinstance(plan, dict) and plan.get("plan_id") in plan_states:
                        plan["enabled"] = plan_states[plan["plan_id"]]
            for plan in plans:
                if isinstance(plan, dict) and plan.get("plan_id") == plan_id:
                    plan["enabled"] = enabled
                    if schedule_version is not None:
                        schedule["version"] = schedule_version
                        if (
                            self.schedules.get("active_schedule_index") == map_index
                            and self.schedules.get("active_schedule_version")
                            != schedule_version
                        ):
                            # The effective batch must confirm active selection at
                            # the new checksum before calendar consumers use it.
                            self.schedules["active_selection_available"] = False
                    schedule["enabled_plan_count"] = sum(
                        1
                        for cached_plan in plans
                        if isinstance(cached_plan, Mapping)
                        and cached_plan.get("enabled")
                    )
                    return
        if (
            schedule_version is not None
            and not unknown_slot_is_unambiguous
            and isinstance(self.schedules, dict)
            and self.schedules.get("active_schedule_index") is None
            and any(
                isinstance(schedule, Mapping)
                and schedule.get("idx") is None
                and schedule.get("version") == schedule_version
                for schedule in schedules
            )
        ):
            self.schedules["active_selection_available"] = False

    def _acknowledge_pending_schedule_plan_states(
        self,
        payload: Mapping[str, Any],
    ) -> None:
        """Clear confirmed writes once an action read observes their result."""
        pending_states = getattr(self, "_pending_schedule_plan_states", None)
        schedules = payload.get("schedules")
        if not isinstance(schedules, Sequence):
            return
        status_versions = getattr(self, "_pending_schedule_status_versions", {})
        for map_index, (version, contradictions) in tuple(status_versions.items()):
            observed = next(
                (
                    entry
                    for entry in schedules
                    if isinstance(entry, Mapping)
                    and entry.get("idx") == map_index
                    and schedule_entry_has_usable_data(entry)
                ),
                None,
            )
            if observed is None:
                continue
            if observed.get("version") == version:
                status_versions[map_index] = (version, 0)
            elif contradictions >= PENDING_SCHEDULE_PLAN_MAX_CONTRADICTORY_READS:
                self._clear_pending_schedule_status_version(map_index)
            else:
                status_versions[map_index] = (version, contradictions + 1)
        if not pending_states:
            return
        pending_contradictions = getattr(
            self,
            "_pending_schedule_plan_state_contradictions",
            None,
        )
        if pending_contradictions is None:
            pending_contradictions = {}
            self._pending_schedule_plan_state_contradictions = pending_contradictions
        for key, (version, enabled) in tuple(pending_states.items()):
            map_index, plan_id = key
            schedule = next(
                (
                    entry
                    for entry in schedules
                    if isinstance(entry, Mapping)
                    and entry.get("idx") == map_index
                    and schedule_entry_has_usable_data(entry)
                ),
                None,
            )
            if schedule is None:
                continue
            if (
                version is not None
                and schedule.get("version") != version
                and map_index not in status_versions
            ):
                pending_states.pop(key, None)
                pending_contradictions.pop(key, None)
                continue
            plans = schedule["plans"]
            plan = next(
                (
                    entry
                    for entry in plans
                    if isinstance(entry, Mapping) and entry.get("plan_id") == plan_id
                ),
                None,
            )
            if plan is None or bool(plan.get("enabled")) == enabled:
                pending_states.pop(key, None)
                pending_contradictions.pop(key, None)
                continue
            contradictory_reads = pending_contradictions.get(key, 0) + 1
            if contradictory_reads > PENDING_SCHEDULE_PLAN_MAX_CONTRADICTORY_READS:
                pending_states.pop(key, None)
                pending_contradictions.pop(key, None)
            else:
                pending_contradictions[key] = contradictory_reads

    def _apply_pending_schedule_plan_states(self) -> None:
        """Keep confirmed toggles visible while cloud readbacks lag."""
        pending_states = getattr(self, "_pending_schedule_plan_states", None)
        if not isinstance(self.schedules, Mapping):
            return
        schedules = self.schedules.get("schedules")
        if not pending_states or not isinstance(schedules, Sequence):
            return
        for (map_index, plan_id), (version, enabled) in pending_states.items():
            matching_numeric_indices = {
                schedule.get("idx")
                for schedule in schedules
                if isinstance(schedule, Mapping)
                and schedule.get("version") == version
                and isinstance(schedule.get("idx"), int)
                and not isinstance(schedule.get("idx"), bool)
            }
            unknown_slot_is_unambiguous = (
                not matching_numeric_indices or matching_numeric_indices == {map_index}
            )
            for schedule in schedules:
                if not isinstance(schedule, dict) or not (
                    schedule.get("idx") == map_index
                    or (
                        version is not None
                        and schedule.get("idx") is None
                        and schedule.get("version") == version
                        and unknown_slot_is_unambiguous
                    )
                ):
                    continue
                if version is not None and schedule.get("version") != version:
                    if map_index not in getattr(
                        self, "_pending_schedule_status_versions", {}
                    ):
                        continue
                    # A map's latest acknowledgement governs its checksum,
                    # independently of older pending plan insertion order.
                    schedule["version"] = getattr(
                        self, "_pending_schedule_status_versions", {}
                    )[map_index][0]
                    if self.schedules.get("active_schedule_index") == map_index:
                        self.schedules["active_selection_available"] = False
                plans = schedule.get("plans")
                if not isinstance(plans, Sequence):
                    continue
                plan_updated = False
                for plan in plans:
                    if isinstance(plan, dict) and plan.get("plan_id") == plan_id:
                        plan["enabled"] = enabled
                        plan_updated = True
                if plan_updated:
                    schedule["enabled_plan_count"] = sum(
                        1
                        for plan in plans
                        if isinstance(plan, Mapping) and plan.get("enabled")
                    )
            if (
                version is not None
                and not unknown_slot_is_unambiguous
                and isinstance(self.schedules, dict)
                and self.schedules.get("active_schedule_index") is None
                and any(
                    isinstance(schedule, Mapping)
                    and schedule.get("idx") is None
                    and schedule.get("version") == version
                    for schedule in schedules
                )
            ):
                self.schedules["active_selection_available"] = False

    def _prune_pending_schedule_writes(
        self,
        known_map_indices: Sequence[int],
    ) -> None:
        """Drop pending writes for maps absent from authoritative app metadata."""
        valid_indices = {-1, *known_map_indices}
        status_versions = getattr(self, "_pending_schedule_status_versions", {})
        for map_index in tuple(status_versions):
            if map_index not in valid_indices:
                self._clear_pending_schedule_status_version(map_index)
        pending_states = getattr(self, "_pending_schedule_plan_states", None)
        pending_state_contradictions = getattr(
            self,
            "_pending_schedule_plan_state_contradictions",
            None,
        )
        if pending_states:
            for key in tuple(pending_states):
                if key[0] in valid_indices:
                    continue
                pending_states.pop(key, None)
                if pending_state_contradictions is not None:
                    pending_state_contradictions.pop(key, None)

        pending_uploads = getattr(self, "_pending_schedule_uploads", None)
        pending_upload_contradictions = getattr(
            self,
            "_pending_schedule_upload_contradictions",
            None,
        )
        pending_active_indices = getattr(
            self,
            "_pending_schedule_upload_active_indices",
            None,
        )
        if pending_uploads:
            for map_index in tuple(pending_uploads):
                if map_index in valid_indices:
                    continue
                pending_uploads.pop(map_index, None)
                if pending_upload_contradictions is not None:
                    pending_upload_contradictions.pop(map_index, None)
                if pending_active_indices is not None:
                    pending_active_indices.discard(map_index)

    def _remember_pending_schedule_upload(
        self,
        *,
        map_index: int,
        plans: Sequence[Mapping[str, Any]],
        schedule_version: int | None,
    ) -> None:
        """Retain a confirmed full upload until an action read settles it."""
        normalized_plans = decode_schedule_payload_text(
            encode_schedule_payload_text(list(plans))
        )
        schedule_cache = getattr(self, "schedules", None)
        schedules = (
            schedule_cache.get("schedules")
            if isinstance(schedule_cache, Mapping)
            else None
        )
        cached_schedule = next(
            (
                schedule
                for schedule in schedules or []
                if isinstance(schedule, Mapping) and schedule.get("idx") == map_index
            ),
            None,
        )
        if schedule_version is None and isinstance(cached_schedule, Mapping):
            cached_version = cached_schedule.get("version")
            if isinstance(cached_version, int) and not isinstance(
                cached_version,
                bool,
            ):
                schedule_version = cached_version

        pending_schedule: dict[str, Any] = {
            "idx": map_index,
            "available": bool(normalized_plans),
            "writable": True,
            "version": schedule_version,
            "plan_count": len(normalized_plans),
            "enabled_plan_count": sum(
                1 for plan in normalized_plans if plan.get("enabled")
            ),
            "plans": normalized_plans,
        }
        if isinstance(cached_schedule, Mapping):
            for key in ("label", "name"):
                if key in cached_schedule:
                    pending_schedule[key] = cached_schedule[key]

        pending_uploads = getattr(self, "_pending_schedule_uploads", None)
        if pending_uploads is None:
            pending_uploads = {}
            self._pending_schedule_uploads = pending_uploads
        pending_uploads[map_index] = pending_schedule
        pending_contradictions = getattr(
            self,
            "_pending_schedule_upload_contradictions",
            None,
        )
        if pending_contradictions is None:
            pending_contradictions = {}
            self._pending_schedule_upload_contradictions = pending_contradictions
        pending_contradictions.pop(map_index, None)
        pending_active_indices = getattr(
            self,
            "_pending_schedule_upload_active_indices",
            None,
        )
        if pending_active_indices is None:
            pending_active_indices = set()
            self._pending_schedule_upload_active_indices = pending_active_indices
        if (
            isinstance(schedule_cache, Mapping)
            and schedule_cache.get("active_schedule_index") == map_index
        ):
            pending_active_indices.add(map_index)
        else:
            pending_active_indices.discard(map_index)

    def _acknowledge_pending_schedule_uploads(
        self,
        payload: Mapping[str, Any],
    ) -> None:
        """Settle full uploads only from authoritative action-slot reads."""
        pending_uploads = getattr(self, "_pending_schedule_uploads", None)
        schedules = payload.get("schedules")
        if not pending_uploads or not isinstance(schedules, Sequence):
            return
        pending_contradictions = getattr(
            self,
            "_pending_schedule_upload_contradictions",
            None,
        )
        if pending_contradictions is None:
            pending_contradictions = {}
            self._pending_schedule_upload_contradictions = pending_contradictions
        pending_active_indices = getattr(
            self,
            "_pending_schedule_upload_active_indices",
            None,
        )
        if pending_active_indices is None:
            pending_active_indices = set()
            self._pending_schedule_upload_active_indices = pending_active_indices

        for map_index, pending_schedule in tuple(pending_uploads.items()):
            schedule = next(
                (
                    entry
                    for entry in schedules
                    if isinstance(entry, Mapping)
                    and entry.get("idx") == map_index
                    and schedule_entry_has_usable_data(entry)
                ),
                None,
            )
            if schedule is None:
                continue
            pending_version = pending_schedule.get("version")
            if (
                pending_version is not None
                and schedule.get("version") != pending_version
            ):
                pending_uploads.pop(map_index, None)
                pending_contradictions.pop(map_index, None)
                pending_active_indices.discard(map_index)
                continue
            if schedule.get("plans") == pending_schedule.get("plans"):
                if map_index in pending_active_indices and isinstance(
                    self.schedules, dict
                ):
                    self.schedules["active_schedule_version"] = pending_version
                    self.schedules["active_schedule_index"] = map_index
                    self.schedules["active_selection_available"] = True
                pending_uploads.pop(map_index, None)
                pending_contradictions.pop(map_index, None)
                pending_active_indices.discard(map_index)
                continue
            contradictory_reads = pending_contradictions.get(map_index, 0) + 1
            if contradictory_reads > PENDING_SCHEDULE_PLAN_MAX_CONTRADICTORY_READS:
                pending_uploads.pop(map_index, None)
                pending_contradictions.pop(map_index, None)
                pending_active_indices.discard(map_index)
            else:
                pending_contradictions[map_index] = contradictory_reads

    def _apply_pending_schedule_uploads(self) -> None:
        """Keep confirmed full uploads visible while cloud readbacks lag."""
        pending_uploads = getattr(self, "_pending_schedule_uploads", None)
        schedule_cache = getattr(self, "schedules", None)
        if not isinstance(schedule_cache, dict):
            return
        schedules = schedule_cache.get("schedules")
        if not pending_uploads or not isinstance(schedules, list):
            return

        for map_index, pending_schedule in pending_uploads.items():
            replaced = False
            for position, schedule in enumerate(schedules):
                if isinstance(schedule, Mapping) and schedule.get("idx") == map_index:
                    schedules[position] = deepcopy(pending_schedule)
                    replaced = True
                    break
            if not replaced:
                schedules.append(deepcopy(pending_schedule))

            pending_version = pending_schedule.get("version")
            unknown_fallback = next(
                (
                    schedule
                    for schedule in schedules
                    if isinstance(schedule, Mapping)
                    and schedule.get("idx") is None
                    and schedule.get("version") == pending_version
                ),
                None,
            )
            if (
                isinstance(unknown_fallback, Mapping)
                and unknown_fallback.get("plans") != pending_schedule.get("plans")
                and schedule_cache.get("active_schedule_index") is None
            ):
                # The batch version cannot identify which colliding slot is
                # active, and its content may predate the confirmed upload.
                schedule_cache["active_selection_available"] = False

    async def async_plan_schedule_upload(
        self,
        *,
        map_index: int,
        plans: Sequence[Mapping[str, Any]],
        chunk_size: int,
        execute: bool,
        confirm_write: bool,
    ) -> dict[str, Any]:
        """Plan or execute a schedule upload and reconcile shared consumers."""
        if not execute:
            result = await self.client.async_plan_app_schedule_upload(
                map_index=map_index,
                plans=plans,
                chunk_size=chunk_size,
                execute=False,
                confirm_write=confirm_write,
            )
            self.last_schedule_write_result = result
            self.async_update_listeners()
            return result

        async with self._schedule_write_lock:
            try:
                result = await self.client.async_plan_app_schedule_upload(
                    map_index=map_index,
                    plans=plans,
                    chunk_size=chunk_size,
                    execute=True,
                    confirm_write=confirm_write,
                )
            except DreameLawnMowerConnectionError as err:
                raise HomeAssistantError(str(err)) from err
            self.last_schedule_write_result = result
            self._invalidate_inflight_schedule_refreshes()
            self._clear_pending_schedule_status_version(map_index)
            pending_states = getattr(self, "_pending_schedule_plan_states", None)
            if pending_states:
                pending_contradictions = getattr(
                    self,
                    "_pending_schedule_plan_state_contradictions",
                    {},
                )
                for key in tuple(pending_states):
                    if key[0] == map_index:
                        pending_states.pop(key, None)
                        pending_contradictions.pop(key, None)
            schedule_version = _schedule_write_version(result)
            self._remember_pending_schedule_upload(
                map_index=map_index,
                plans=plans,
                schedule_version=schedule_version,
            )
            # Never let a recently cached pre-upload payload hide the new plans.
            self.schedules = invalidate_schedule_slot(
                getattr(self, "schedules", None),
                map_index,
                schedule_version=schedule_version,
            )
            self._apply_pending_schedule_uploads()
            self.schedules_refreshed_at = None
            try:
                await self.async_refresh_schedules(force=True)
            finally:
                self.async_update_listeners()
            return result

    async def async_set_schedule_task_start_time(
        self, *, map_index: int, plan_id: int, week_day: int,
        task_index: int, start: int, execute: bool, confirm_write: bool,
    ) -> dict[str, Any]:
        """Keep a dispatched write and its reconciliation alive on cancellation."""
        operation = asyncio.create_task(self._async_set_schedule_task_start_time(
            map_index=map_index, plan_id=plan_id, week_day=week_day,
            task_index=task_index, start=start, execute=execute,
            confirm_write=confirm_write,
        ))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            drain = asyncio.gather(operation, return_exceptions=True)
            while not drain.done():
                try:
                    await asyncio.shield(drain)
                except asyncio.CancelledError:
                    # Repeated caller cancellation must not reach the worker.
                    continue
            raise

    async def _async_set_schedule_task_start_time(
        self, *, map_index: int, plan_id: int, week_day: int,
        task_index: int, start: int, execute: bool, confirm_write: bool,
    ) -> dict[str, Any]:
        """Publish native readback from an existing task's guarded time edit."""
        async with self._schedule_write_lock:
            known_active = (
                isinstance(self.schedules, Mapping)
                and self.schedules.get("active_schedule_index") == map_index
                and self.schedules.get("active_selection_available") is not False
            )
            try:
                result = await self.client.async_set_app_schedule_task_start_time(
                    map_index=map_index, plan_id=plan_id, week_day=week_day,
                    task_index=task_index, start=start, execute=execute,
                    confirm_write=confirm_write,
                )
            except Exception as err:
                # A final failure can follow accepted chunks; refresh real state.
                if execute and attempted_write_fields(err):
                    self._invalidate_inflight_schedule_refreshes()
                    self._clear_schedule_time_edit_overlays(map_index)
                    self.schedules = invalidate_schedule_slot(
                        self.schedules, map_index
                    )
                    self.schedules_refreshed_at = None
                    try:
                        await self.async_refresh_schedules(force=True)
                    finally:
                        self.async_update_listeners()
                raise HomeAssistantError(str(err)) from err
            self.last_schedule_write_result = result
            if result.get("confirmed") and result.get("executed"):
                self._invalidate_inflight_schedule_refreshes()
                self._clear_schedule_time_edit_overlays(map_index)
                versions = getattr(self, "_pending_schedule_status_versions", None)
                if versions is None:
                    versions = {}
                    self._pending_schedule_status_versions = versions
                versions[map_index] = (result["version"], 0)
                active_indices = getattr(
                    self, "_pending_schedule_status_active_indices", None
                )
                if active_indices is None:
                    active_indices = set()
                    self._pending_schedule_status_active_indices = active_indices
                if known_active:
                    active_indices.add(map_index)
                self.schedules = merge_app_schedule_payload(
                    self.schedules,
                    {"schedules": [result["confirmed_schedule"]]},
                    expected_indices=[map_index], partial_refresh=True,
                )
                self.schedules_refreshed_at = None
                try:
                    await self.async_refresh_schedules(force=True)
                finally:
                    self.async_update_listeners()
            self.async_update_listeners()
            return result

    def _clear_schedule_time_edit_overlays(self, map_index: int) -> None:
        """Retire pre-edit confirmations before publishing a new native row."""
        self._clear_pending_schedule_status_version(map_index)
        for attribute in (
            "_pending_schedule_uploads", "_pending_schedule_upload_contradictions",
        ):
            getattr(self, attribute, {}).pop(map_index, None)
        getattr(self, "_pending_schedule_upload_active_indices", set()).discard(
            map_index
        )
        for attribute in (
            "_pending_schedule_plan_states",
            "_pending_schedule_plan_state_contradictions",
        ):
            cache = getattr(self, attribute, {})
            for key in tuple(cache):
                if key[0] == map_index:
                    cache.pop(key, None)

    async def async_refresh_batch_device_data(
        self,
        *,
        force: bool = False,
        source: str = "batch_device_data_auto",
    ) -> dict[str, Any] | None:
        """Refresh cached batch device data without failing the main poll."""
        if not await async_prepare_map_switch_metadata(self):
            return self.batch_device_data
        switch_event = getattr(self, "_last_map_switch_event_at", None)
        now = datetime.now(UTC)
        if (
            not force
            and self.batch_device_data is not None
            and self.batch_device_data_refreshed_at is not None
            and now - self.batch_device_data_refreshed_at
            < BATCH_DEVICE_DATA_REFRESH_INTERVAL
        ):
            return self.batch_device_data

        schedule_generation = getattr(self, "_schedule_cache_generation", 0)
        preference_map_index_hints, _ = _app_preference_map_index_hints(
            getattr(self, "app_maps", None)
        )
        preference_read_generation = self._begin_preference_read()
        preference_read_started_at = datetime.now(UTC)
        try:
            try:
                (
                    batch_schedule,
                    batch_mowing_preferences,
                    batch_ota_info,
                    batch_schedule_generation,
                    direct_mowing_preferences,
                    batch_convergence_preferences,
                ) = await self._async_fetch_batch_device_data(force=force)
            except Exception as err:  # noqa: BLE001 - best-effort extra metadata
                _LOGGER.debug("Failed to refresh batch device data: %s", err)
                current_preferences = (
                    self.batch_device_data.get("batch_mowing_preferences")
                    if isinstance(self.batch_device_data, Mapping)
                    else None
                )
                if isinstance(self.batch_device_data, Mapping) and isinstance(
                    current_preferences, Mapping
                ):
                    updated_batch_device_data = dict(self.batch_device_data)
                    updated_batch_device_data["batch_mowing_preferences"] = (
                        self._reconcile_pending_preference_readbacks(
                            current_preferences,
                            allow_convergence=False,
                            observed_after=preference_read_started_at,
                        )
                    )
                    self.batch_device_data = updated_batch_device_data
                return self.batch_device_data
            if switch_event != getattr(self, "_last_map_switch_event_at", None):
                return self.batch_device_data
            preference_read_is_current = self._preference_read_can_publish(
                preference_read_generation
            )
            preference_refresh_succeeded = bool(
                direct_mowing_preferences is not None
                or batch_convergence_preferences is not None
            )
            if preference_read_is_current and preference_refresh_succeeded:
                if direct_mowing_preferences is not None:
                    self._reconcile_pending_preference_readbacks(
                        direct_mowing_preferences,
                        allow_convergence=False,
                        authoritative=True,
                        observed_after=preference_read_started_at,
                    )
                if batch_convergence_preferences is not None and (
                    self._preference_read_can_converge(preference_read_generation)
                ):
                    self._reconcile_pending_preference_readbacks(
                        batch_convergence_preferences,
                        allow_convergence=True,
                        observed_after=preference_read_started_at,
                    )
                batch_mowing_preferences = self._reconcile_pending_preference_readbacks(
                    batch_mowing_preferences,
                    allow_convergence=False,
                    observed_after=preference_read_started_at,
                )
            else:
                current_preferences = (
                    self.batch_device_data.get("batch_mowing_preferences")
                    if isinstance(self.batch_device_data, Mapping)
                    else None
                )
                if isinstance(current_preferences, Mapping):
                    batch_mowing_preferences = (
                        self._reconcile_pending_preference_readbacks(
                            current_preferences,
                            allow_convergence=False,
                            observed_after=preference_read_started_at,
                        )
                    )

            payload = {
                "captured_at": now.isoformat(),
                "source": source,
                "batch_schedule": batch_schedule,
                "batch_mowing_preferences": batch_mowing_preferences,
                "batch_ota_info": batch_ota_info,
            }
            self.batch_device_data = payload
            preference_refresh_complete = _mowing_preference_refresh_read_complete(
                direct_mowing_preferences,
                batch_convergence_preferences,
                expected_map_indices=preference_map_index_hints,
            )
            if getattr(self, "_pending_preference_confirmations", []):
                preference_refresh_complete = False
            if preference_read_is_current:
                self.batch_device_data_refreshed_at = (
                    now if preference_refresh_complete else None
                )
            if preference_read_is_current and preference_refresh_succeeded:
                self._mark_preference_read_published(
                    preference_read_generation,
                    complete=preference_refresh_complete,
                )
                self._confirm_map_preferences(
                    batch_mowing_preferences,
                    direct_mowing_preferences,
                    batch_convergence_preferences,
                )
            if (
                batch_schedule is not self.schedules
                and self._schedule_refresh_is_current(schedule_generation)
            ):
                self._cache_batch_schedules(
                    batch_schedule,
                    now=now,
                    read_generation=batch_schedule_generation,
                )
            return payload
        finally:
            self._finish_preference_read(preference_read_generation)

    async def async_plan_mowing_preference_update(
        self,
        *,
        map_index: int,
        area_id: int | None,
        changes: Mapping[str, Any],
        execute: bool,
        confirm_write: bool,
    ) -> dict[str, Any]:
        """Serialize full-payload mowing preference reads and writes."""
        guard_mowing_height_changes(
            getattr(getattr(self.client, "descriptor", None), "model", None),
            changes,
            getattr(getattr(self.client, "descriptor", None), "display_model", None),
        )
        async with self._preference_write_lock:
            switch_event = getattr(self, "_last_map_switch_event_at", None)
            switch_unsettled = (
                getattr(self, "_map_switch_inventory_pending_event", None) is not None
            )
            revision = advertised_map_revisions(getattr(self, "app_maps", None)).get(
                map_index
            )
            try:
                result = await self.client.async_plan_app_mowing_preference_update(
                    map_index=map_index,
                    area_id=area_id,
                    changes=changes,
                    execute=execute,
                    confirm_write=confirm_write,
                )
            except (Exception, asyncio.CancelledError) as err:
                attempted_fields = attempted_write_fields(err)
                if execute and attempted_fields:
                    self._pending_preference_confirmations = (
                        invalidate_preference_confirmations(
                            getattr(self, "_pending_preference_confirmations", []),
                            map_index=map_index,
                            area_id=area_id,
                            fields=attempted_fields,
                        )
                    )
                    if isinstance(err, asyncio.CancelledError):
                        # Shutdown may make fresh I/O unavailable. Expire the
                        # cache and fence older reads before cancellation escapes.
                        self.batch_device_data_refreshed_at = None
                        self._mark_preference_read_published(
                            getattr(self, "_preference_read_generation", 0),
                            complete=False,
                        )
                        with suppress(Exception):
                            self.async_update_listeners()
                    else:
                        await self._async_reconcile_mowing_preference_write(
                            suppress_errors=True,
                        )
                raise
            self.last_preference_write_result = result
            if execute:
                switched = switch_unsettled or switch_event != getattr(
                    self, "_last_map_switch_event_at", None
                )
                # An inventory that is still due checks the garden once more.
                same_garden = revision is not None and revision == (
                    advertised_map_revisions(getattr(self, "app_maps", None)).get(
                        map_index
                    )
                )
                await self._async_reconcile_mowing_preference_write(
                    confirmed_result=result,
                    garden_uncertain=switched and not same_garden,
                )
            else:
                self.async_update_listeners()
            return result

    async def _async_reconcile_mowing_preference_write(
        self,
        *,
        confirmed_result: Mapping[str, Any] | None = None,
        garden_uncertain: bool = False,
        suppress_errors: bool = False,
    ) -> None:
        """Refresh coordinator state after a possibly applied preference write."""
        self.batch_device_data_refreshed_at = None
        if suppress_errors:
            try:
                await self.async_refresh_batch_device_data(
                    force=True,
                    source="mowing_preference_write",
                )
                await self.async_request_refresh()
            except Exception as err:  # noqa: BLE001 - preserve write failure
                _LOGGER.debug(
                    "Failed to reconcile mower preferences after a write error: %s",
                    err,
                )
            try:
                self.async_update_listeners()
            except Exception as err:  # noqa: BLE001 - preserve write failure
                _LOGGER.debug(
                    "Failed to notify preference listeners after a write error: %s",
                    err,
                )
            return

        try:
            confirmed_at = datetime.now(UTC)
            self._pending_preference_confirmations = retain_confirmed_preference_write(
                getattr(self, "_pending_preference_confirmations", []),
                confirmed_result or {},
                confirmed_at=confirmed_at,
            )
            reconciled = None
            if garden_uncertain:
                # The slot may hold another garden now. The write still replaces
                # older ones, but only a new read can tell the current values.
                self._pending_preference_confirmations = [
                    item
                    for item in self._pending_preference_confirmations
                    if item.confirmed_at != confirmed_at
                ]
            else:
                reconciled = merge_confirmed_preference_readback(
                    self.batch_device_data,
                    confirmed_result or {},
                    confirmed_at=confirmed_at,
                )
            if reconciled is not None:
                reconciled["captured_at"] = confirmed_at.isoformat()
                reconciled["source"] = "mowing_preference_write_readback"
                self.batch_device_data = reconciled
            else:
                await self.async_refresh_batch_device_data(
                    force=True,
                    source="mowing_preference_write",
                )
            await self.async_request_refresh()
        finally:
            self.async_update_listeners()

    async def async_refresh_mowing_preferences(
        self,
        *,
        source: str,
    ) -> dict[str, Any] | None:
        """Refresh mower preferences after the mower announces a change."""
        async with self._preference_write_lock:
            if not await async_prepare_map_switch_metadata(self):
                return None
            switch_event = getattr(self, "_last_map_switch_event_at", None)
            preference_read_generation = self._begin_preference_read()
            preference_read_started_at = datetime.now(UTC)
            try:
                map_index_hints, map_slot_index_hints = _app_preference_map_index_hints(
                    self.app_maps
                )
                (
                    preferences,
                    direct_preferences,
                    batch_convergence_preferences,
                ) = await self._async_get_current_mowing_preferences(
                    map_index_hints=map_index_hints,
                    map_slot_index_hints=map_slot_index_hints,
                    map_hints_authoritative=_app_map_hints_are_authoritative(
                        getattr(self, "app_maps", None),
                        refresh_succeeded=getattr(
                            self,
                            "app_maps_refresh_succeeded",
                            False,
                        ),
                    ),
                )
                if switch_event != getattr(self, "_last_map_switch_event_at", None):
                    return None
                if not self._preference_read_can_publish(preference_read_generation):
                    if not getattr(self, "_published_preference_read_complete", False):
                        self.batch_device_data_refreshed_at = None
                        return None
                    return (
                        self.batch_device_data.get("batch_mowing_preferences")
                        if isinstance(self.batch_device_data, Mapping)
                        else None
                    )
                preference_refresh_succeeded = bool(
                    direct_preferences is not None
                    or batch_convergence_preferences is not None
                )
                if not preference_refresh_succeeded:
                    _LOGGER.debug(
                        "Mowing preference refresh failed; retaining cached data"
                    )
                    # Keep the cached payload visible, but do not acknowledge
                    # the realtime event or let a stale batch timestamp defer
                    # its next read attempt.
                    self.batch_device_data_refreshed_at = None
                    return None
                if not _mowing_preferences_read_succeeded(preferences):
                    _LOGGER.debug("Mowing preference refresh returned no usable maps")
                    return None

                if direct_preferences is not None:
                    self._reconcile_pending_preference_readbacks(
                        direct_preferences,
                        allow_convergence=False,
                        authoritative=True,
                        observed_after=preference_read_started_at,
                    )
                if batch_convergence_preferences is not None and (
                    self._preference_read_can_converge(preference_read_generation)
                ):
                    self._reconcile_pending_preference_readbacks(
                        batch_convergence_preferences,
                        allow_convergence=True,
                        observed_after=preference_read_started_at,
                    )
                preferences = self._reconcile_pending_preference_readbacks(
                    preferences,
                    allow_convergence=False,
                    observed_after=preference_read_started_at,
                )

                payload = dict(self.batch_device_data or {})
                payload["captured_at"] = datetime.now(UTC).isoformat()
                payload["source"] = source
                payload["batch_mowing_preferences"] = preferences
                preference_refresh_complete = _mowing_preference_refresh_read_complete(
                    direct_preferences,
                    batch_convergence_preferences,
                    expected_map_indices=map_index_hints,
                )
                self._mark_preference_read_published(
                    preference_read_generation,
                    complete=preference_refresh_complete,
                )
                self.batch_device_data = payload
                self._confirm_map_preferences(
                    preferences,
                    direct_preferences,
                    batch_convergence_preferences,
                )
                if preference_refresh_complete:
                    return preferences
                self.batch_device_data_refreshed_at = None
                self.async_update_listeners()
                return None
            finally:
                self._finish_preference_read(preference_read_generation)

    def _reconcile_pending_preference_readbacks(
        self,
        preferences: Mapping[str, Any],
        *,
        allow_convergence: bool,
        authoritative: bool = False,
        observed_after: datetime | None = None,
    ) -> dict[str, Any]:
        """Keep exact write fields until batch or direct state supersedes them."""
        reconciled, pending = reconcile_pending_preference_readbacks(
            preferences,
            getattr(self, "_pending_preference_confirmations", []),
            allow_convergence=allow_convergence,
            authoritative=authoritative,
            observed_after=observed_after,
        )
        self._pending_preference_confirmations = pending
        return reconciled

    def _begin_preference_read(self) -> int:
        """Track a preference read until its result can no longer publish."""
        generation = getattr(self, "_preference_read_generation", 0) + 1
        self._preference_read_generation = generation
        active = getattr(self, "_active_preference_read_generations", None)
        if active is None:
            active = set()
            self._active_preference_read_generations = active
        active.add(generation)
        return generation

    def _preference_read_can_converge(self, generation: int) -> bool:
        """Return whether no other preference read can publish after this one."""
        return getattr(self, "_active_preference_read_generations", set()) == {
            generation
        }

    def _preference_read_can_publish(self, generation: int) -> bool:
        """Return whether no newer usable preference read has published."""
        return generation > getattr(
            self,
            "_published_preference_read_generation",
            0,
        )

    def _mark_preference_read_published(
        self,
        generation: int,
        *,
        complete: bool,
    ) -> None:
        """Remember the newest preference read that published usable data."""
        if generation >= getattr(self, "_published_preference_read_generation", 0):
            self._published_preference_read_generation = generation
            self._published_preference_read_complete = complete

    def _confirm_map_preferences(
        self,
        published: Mapping[str, Any],
        direct_preferences: Mapping[str, Any] | None,
        batch_preferences: Mapping[str, Any] | None,
    ) -> None:
        """Trust each map again once its own read after a switch is complete."""
        current = getattr(self, "_maps_with_current_preferences", None)
        if current is None:
            return
        # The inventory read that precedes this one already retired writes
        # confirmed for a replaced garden, so any that remain belong here.
        current.update(
            map_index
            for map_index in _mowing_preference_map_indices(published)
            if _mowing_preference_refresh_read_complete(
                direct_preferences,
                batch_preferences,
                expected_map_indices=(map_index,),
            )
        )

    def _finish_preference_read(self, generation: int) -> None:
        """Mark a preference read as unable to publish further state."""
        getattr(self, "_active_preference_read_generations", set()).discard(generation)

    async def _async_fetch_batch_device_data(
        self,
        *,
        force: bool = False,
    ) -> tuple[
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
        int,
        dict[str, Any] | None,
        dict[str, Any] | None,
    ]:
        """Fetch batch schedule, settings, and OTA payloads in parallel."""
        cached_schedule = None if force else self._fresh_batch_schedule()
        map_index_hints, map_slot_index_hints = _app_preference_map_index_hints(
            self.app_maps
        )
        if cached_schedule is None:
            schedule_generation = self._begin_schedule_read()
            map_index_hint = self._schedule_map_index_hint()
            schedule, preference_result, ota = await asyncio.gather(
                self._async_get_shared_batch_schedules(
                    map_index_hint=map_index_hint,
                    force=force,
                ),
                self._async_get_current_mowing_preferences(
                    map_index_hints=map_index_hints,
                    map_slot_index_hints=map_slot_index_hints,
                    map_hints_authoritative=_app_map_hints_are_authoritative(
                        getattr(self, "app_maps", None),
                        refresh_succeeded=getattr(
                            self,
                            "app_maps_refresh_succeeded",
                            False,
                        ),
                    ),
                ),
                self.client.async_get_batch_ota_info(include_raw=False),
            )
            if self._schedule_map_index_hint() != map_index_hint:
                self._invalidate_schedule_map_hint()
                schedule = _discard_stale_batch_schedule(schedule)
            preferences, direct_preferences, batch_preferences = preference_result
            return (
                schedule,
                preferences,
                ota,
                schedule_generation,
                direct_preferences,
                batch_preferences,
            )

        preference_result, batch_ota_info = await asyncio.gather(
            self._async_get_current_mowing_preferences(
                map_index_hints=map_index_hints,
                map_slot_index_hints=map_slot_index_hints,
                map_hints_authoritative=_app_map_hints_are_authoritative(
                    getattr(self, "app_maps", None),
                    refresh_succeeded=getattr(
                        self,
                        "app_maps_refresh_succeeded",
                        False,
                    ),
                ),
            ),
            self.client.async_get_batch_ota_info(include_raw=False),
        )
        (
            batch_mowing_preferences,
            direct_preferences,
            batch_preferences,
        ) = preference_result
        return (
            cached_schedule,
            batch_mowing_preferences,
            batch_ota_info,
            getattr(self, "_published_schedule_read_generation", 0),
            direct_preferences,
            batch_preferences,
        )

    async def _async_get_current_mowing_preferences(
        self,
        *,
        map_index_hints: Sequence[int],
        map_slot_index_hints: Sequence[int],
        map_hints_authoritative: bool = False,
    ) -> tuple[
        dict[str, Any],
        dict[str, Any] | None,
        dict[str, Any] | None,
    ]:
        """Read current PREI/PRE state with batch fallback for missing areas."""
        cached_device_data = getattr(self, "batch_device_data", None)
        cached_preferences = (
            cached_device_data.get("batch_mowing_preferences")
            if isinstance(cached_device_data, Mapping)
            else None
        )
        pending_map_indices = {
            item.map_index
            for item in getattr(self, "_pending_preference_confirmations", [])
        }
        cached_map_indices = _mowing_preference_map_indices(
            cached_preferences if isinstance(cached_preferences, Mapping) else None
        )
        if (
            map_hints_authoritative
            and not map_index_hints
            and not pending_map_indices
        ):
            empty_preferences: dict[str, Any] = {
                "source": "authoritative_app_map_inventory",
                "available": True,
                "map_inventory_authoritative": True,
                "maps": [],
                "errors": [],
            }
            return empty_preferences, empty_preferences, None
        direct_map_indices = (
            sorted(
                {
                    *map_index_hints,
                    *(() if map_hints_authoritative else cached_map_indices),
                    *pending_map_indices,
                }
            )
            or None
        )
        direct_preferences: dict[str, Any] | None = None
        try:
            direct_preferences = await self.client.async_get_mowing_preferences(
                include_raw=False,
                map_indices=direct_map_indices,
            )
        except Exception as err:  # noqa: BLE001 - use batch fallback
            _LOGGER.debug(
                "Direct mowing preference refresh failed; using batch fallback: %s",
                err,
            )
        if (
            map_hints_authoritative
            and isinstance(direct_preferences, Mapping)
            and direct_map_indices is not None
            and not set(_mowing_preference_map_indices(direct_preferences)).issubset(
                direct_map_indices
            )
        ):
            direct_preferences = _mowing_preferences_for_map_indices(
                direct_preferences,
                direct_map_indices,
            )

        direct_complete = bool(
            direct_preferences
            and _direct_mowing_preferences_read_complete(direct_preferences)
        )
        if (
            direct_preferences is not None
            and direct_complete
            and not pending_map_indices
        ):
            if not mowing_preferences_need_optional_fallback(direct_preferences):
                return direct_preferences, direct_preferences, None

        expected_map_indices = (
            tuple(direct_map_indices or ())
            or tuple(map_index_hints)
            or _mowing_preference_map_indices(direct_preferences)
        )
        effective_cached_preferences = cached_preferences
        if map_hints_authoritative and isinstance(cached_preferences, Mapping):
            effective_cached_preferences = _mowing_preferences_for_map_indices(
                cached_preferences,
                expected_map_indices,
            )
        usable_cached_preferences: Mapping[str, Any] | None = (
            effective_cached_preferences
            if isinstance(effective_cached_preferences, Mapping)
            and _mowing_preferences_read_succeeded(effective_cached_preferences)
            else None
        )

        try:
            batch_request: dict[str, Any] = {
                "include_raw": False,
                "map_index_hints": map_index_hints,
                "map_slot_index_hints": map_slot_index_hints,
            }
            if map_hints_authoritative:
                batch_request["map_indices"] = list(expected_map_indices)
            batch_preferences = await self.client.async_get_batch_mowing_preferences(
                **batch_request
            )
        except Exception as err:  # noqa: BLE001 - retain partial direct evidence
            _LOGGER.debug("Failed to refresh batch mowing preferences: %s", err)
            batch_preferences = {}
        if map_hints_authoritative and isinstance(batch_preferences, Mapping):
            batch_preferences = _mowing_preferences_for_map_indices(
                batch_preferences,
                expected_map_indices,
            )

        batch_preferences_succeeded = _mowing_preferences_read_succeeded(
            batch_preferences
        )
        batch_preferences_complete = bool(
            batch_preferences_succeeded
            and _batch_mowing_preferences_read_complete(
                batch_preferences,
                expected_map_indices=expected_map_indices,
            )
        )
        effective_batch_preferences = batch_preferences
        if (
            batch_preferences_succeeded
            and not batch_preferences_complete
            and usable_cached_preferences is not None
        ):
            effective_batch_preferences = merge_mowing_preference_readbacks(
                batch_preferences,
                usable_cached_preferences,
                source="batch_device_data_mowing_preferences_with_cache_fallback",
            )
        if direct_preferences and _mowing_preferences_read_succeeded(
            direct_preferences
        ):
            fallback_preferences = (
                effective_batch_preferences
                if batch_preferences_succeeded
                else dict(usable_cached_preferences)
                if usable_cached_preferences is not None
                else batch_preferences
            )
            return (
                merge_mowing_preference_readbacks(
                    direct_preferences,
                    fallback_preferences,
                ),
                direct_preferences,
                batch_preferences if batch_preferences_succeeded else None,
            )
        if batch_preferences_succeeded:
            return effective_batch_preferences, None, batch_preferences
        if usable_cached_preferences is not None:
            return dict(usable_cached_preferences), None, None
        return batch_preferences, None, None

    def _schedule_map_index_hint(self) -> int | None:
        """Return the safest available writable-slot hint for batch decoding."""
        map_index_hint = getattr(self, "selected_map_index", None)
        if map_index_hint is None:
            map_index_hint = active_map_index(getattr(self, "app_maps", None))
        known_map_indices = _app_map_index_hints(getattr(self, "app_maps", None))
        if map_index_hint is None and len(known_map_indices) == 1:
            map_index_hint = known_map_indices[0]
        return map_index_hint

    async def _async_get_shared_batch_schedules(
        self,
        *,
        map_index_hint: int | None,
        force: bool,
    ) -> dict[str, Any]:
        """Coalesce aligned schedule and batch-metadata cloud reads."""
        discover_map_index = map_index_hint is not None
        key = (
            map_index_hint, discover_map_index,
            getattr(self, "_last_map_switch_event_at", None),
        )
        loop = asyncio.get_running_loop()
        task = cast(
            asyncio.Task[dict[str, Any]] | None,
            getattr(self, "_batch_schedule_read_task", None),
        )
        completed_at = getattr(self, "_batch_schedule_read_completed_at", None)
        reusable_result = (
            task is not None
            and task.done()
            and not force
            and completed_at is not None
            and loop.time() - completed_at <= BATCH_SCHEDULE_RESULT_COALESCE_SECONDS
        )
        if (
            task is None
            or getattr(self, "_batch_schedule_read_key", None) != key
            or (task.done() and not reusable_result)
        ):
            options: dict[str, Any] = {
                "include_raw": False,
                "map_index_hint": map_index_hint,
            }
            if not discover_map_index:
                # App-map discovery already ran in this metadata cycle. Batch
                # decoding can safely retain an explicit unknown slot.
                options["discover_map_index"] = False
            task = asyncio.create_task(self.client.async_get_batch_schedules(**options))
            self._batch_schedule_read_task = task
            batch_tasks = getattr(self, "_batch_schedule_read_tasks", None)
            if batch_tasks is None:
                batch_tasks = set()
                self._batch_schedule_read_tasks = batch_tasks
            batch_tasks.add(task)
            self._batch_schedule_read_key = key
            self._batch_schedule_read_completed_at = None

            def record_completion(completed: asyncio.Task[dict[str, Any]]) -> None:
                if getattr(self, "_batch_schedule_read_task", None) is completed:
                    self._batch_schedule_read_completed_at = loop.time()
                if not completed.cancelled():
                    with suppress(Exception):
                        completed.exception()
                batch_tasks.discard(completed)

            task.add_done_callback(record_completion)
        return await asyncio.shield(task)

    def _fresh_batch_schedule(self) -> dict[str, Any] | None:
        """Return the recent shared schedule cache when batch-sourced."""
        refreshed_at = self.schedules_refreshed_at
        if (
            not isinstance(self.schedules, dict)
            or self.schedules.get("source")
            not in {
                "batch_device_data_schedule",
                "app_action_schedule_with_batch_refresh",
            }
            or refreshed_at is None
            or datetime.now(UTC) - refreshed_at >= SCHEDULE_REFRESH_INTERVAL
        ):
            return None
        return self.schedules

    async def async_refresh_firmware_update_support(
        self,
        *,
        force: bool = False,
    ) -> DreameLawnMowerFirmwareUpdateSupport | None:
        """Refresh cached firmware/update support without failing the main poll."""
        now = datetime.now(UTC)
        if (
            not force
            and self.firmware_update_support is not None
            and self.firmware_update_support_refreshed_at is not None
            and now - self.firmware_update_support_refreshed_at
            < FIRMWARE_UPDATE_REFRESH_INTERVAL
        ):
            return self.firmware_update_support

        try:
            support = await self.client.async_get_firmware_update_support(
                refresh=False,
                include_cloud=True,
                language="en",
            )
        except Exception as err:  # noqa: BLE001 - best-effort extra metadata
            _LOGGER.debug("Failed to refresh firmware update support: %s", err)
            self.firmware_update_support_refreshed_at = None
            return self.firmware_update_support

        self.firmware_update_support = support
        self.firmware_update_support_refreshed_at = now
        return support

    async def async_refresh_app_map_objects(
        self,
        *,
        force: bool = False,
        source: str = "app_map_objects_auto",
    ) -> dict[str, Any] | None:
        """Refresh cached read-only 3D map object metadata."""
        if not await async_prepare_map_switch_metadata(self):
            return self.app_map_objects
        switch_event = getattr(self, "_last_map_switch_event_at", None)
        now = datetime.now(UTC)
        if (
            not force
            and self.app_map_objects is not None
            and self.app_map_objects_refreshed_at is not None
            and now - self.app_map_objects_refreshed_at
            < APP_MAP_OBJECT_REFRESH_INTERVAL
        ):
            return self.app_map_objects

        try:
            app_map_objects = await self.client.async_get_app_map_objects(
                include_urls=False,
            )
        except Exception as err:  # noqa: BLE001 - best-effort extra metadata
            _LOGGER.debug("Failed to refresh app map objects: %s", err)
            if switch_event == getattr(self, "_last_map_switch_event_at", None):
                self.app_map_objects_refreshed_at = None
            return self.app_map_objects

        if switch_event != getattr(self, "_last_map_switch_event_at", None):
            return self.app_map_objects
        payload = {
            "captured_at": now.isoformat(),
            "source": source,
            "app_map_objects": app_map_objects,
        }
        self.app_map_objects = payload
        self.app_map_objects_refreshed_at = now
        return payload

    async def async_refresh_vector_map_details(
        self,
        *,
        force: bool = False,
        source: str = "vector_map_auto",
    ) -> dict[str, Any] | None:
        """Refresh cached batch vector-map details without failing the main poll."""
        if not await async_prepare_map_switch_metadata(self):
            return self.vector_map_details
        switch_event = getattr(self, "_last_map_switch_event_at", None)
        now = datetime.now(UTC)
        if (
            not force
            and self.vector_map_details is not None
            and self.vector_map_details_refreshed_at is not None
            and now - self.vector_map_details_refreshed_at < VECTOR_MAP_REFRESH_INTERVAL
        ):
            return self.vector_map_details

        try:
            vector_map_details = await self.client.async_get_vector_map_details(
                app_maps=self.app_maps,
            )
        except Exception as err:  # noqa: BLE001 - best-effort extra metadata
            _LOGGER.debug("Failed to refresh vector map details: %s", err)
            if switch_event == getattr(self, "_last_map_switch_event_at", None):
                self.vector_map_details_refreshed_at = None
            return self.vector_map_details

        if switch_event != getattr(self, "_last_map_switch_event_at", None):
            return self.vector_map_details
        payload = dict(vector_map_details)
        payload.setdefault("captured_at", now.isoformat())
        payload["source"] = source
        self.vector_map_details = payload
        self.vector_map_details_refreshed_at = now
        return payload

    async def async_refresh_app_maps(
        self,
        *,
        force: bool = False,
        source: str = "app_maps_auto",
    ) -> dict[str, Any] | None:
        """Refresh cached app-map payloads without failing the main poll."""
        if not await async_prepare_map_switch_metadata(self, require_inventory=False):
            return self.app_maps
        now = datetime.now(UTC)
        switch_event = getattr(self, "_last_map_switch_event_at", None)
        identity_generation = getattr(self, "_runtime_map_identity_generation", 0)
        if (
            not force
            and self.app_maps is not None
            and self.app_maps_refreshed_at is not None
            and now - self.app_maps_refreshed_at < APP_MAP_REFRESH_INTERVAL
        ):
            return self.app_maps

        previous_map_indices = set(
            _app_map_index_hints(getattr(self, "app_maps", None))
        )
        previous_map_hints_authoritative = _app_map_hints_are_authoritative(
            getattr(self, "app_maps", None),
            refresh_succeeded=getattr(
                self,
                "app_maps_refresh_succeeded",
                False,
            ),
        )
        try:
            app_maps = await self.client.async_get_app_maps(
                include_payload=True,
                include_objects=False,
                include_object_urls=False,
            )
        except Exception as err:  # noqa: BLE001 - best-effort extra metadata
            _LOGGER.debug("Failed to refresh app maps: %s", err)
            if switch_event != getattr(self, "_last_map_switch_event_at", None):
                return self.app_maps
            refreshed_at = self.app_maps_refreshed_at
            if (
                isinstance(refreshed_at, datetime) and refreshed_at > now
            ) or identity_generation != getattr(
                self, "_runtime_map_identity_generation", 0
            ):
                return self.app_maps
            self.app_maps_refresh_succeeded = False
            return self.app_maps

        if switch_event != getattr(self, "_last_map_switch_event_at", None):
            # A switch can settle on the same index with different geometry.
            # Keep newer cache state intact regardless of this read's outcome.
            return self.app_maps
        payload = dict(app_maps)
        current_idx = active_map_index(payload)
        if (
            getattr(self, "_map_switch_inventory_pending_event", None) is not None
            and current_idx != getattr(self, "_runtime_active_map_index", None)
        ):
            # MAPL can settle before the complete download reflects the switch.
            # Retain its identity and keep this inventory eligible for retry.
            self._map_switch_pending_event = self._map_switch_inventory_pending_event
            self._invalidate_runtime_map_identity()
            return self.app_maps
        identity_at = getattr(self, "_runtime_map_index_refreshed_at", None)
        newer_geometry_at = self.app_maps_refreshed_at
        if isinstance(newer_geometry_at, datetime) and newer_geometry_at > now:
            return self.app_maps
        if (
            identity_at is not None
            and now < identity_at
            and current_idx != self._runtime_active_map_index
        ) or (
            identity_generation != getattr(self, "_runtime_map_identity_generation", 0)
            and (identity_at is None or current_idx != self._runtime_active_map_index)
        ):
            # A completed download cannot revive inventory from before a switch
            # or contradict a newer MAPL read. Retry without changing selections.
            self.app_maps_refreshed_at = None
            self.app_maps_refresh_succeeded = False
            return self.app_maps
        payload.setdefault("captured_at", now.isoformat())
        payload["source"] = source
        previous_revisions = advertised_map_revisions(self.app_maps)
        self.app_maps = payload
        self.app_maps_refreshed_at = now
        self.app_maps_refresh_succeeded = payload.get("map_list_valid") is True
        if self.app_maps_refresh_succeeded:
            if getattr(self, "_map_switch_inventory_pending_event", None) is not None:
                self._pending_preference_confirmations = (
                    retire_replaced_map_confirmations(
                        getattr(self, "_pending_preference_confirmations", []),
                        previous_revisions,
                        advertised_map_revisions(payload),
                    )
                )
            self._map_switch_inventory_pending_event = None
            self._map_switch_pending_event = None
        if (
            identity_at is not None
            and now >= identity_at
            and self.app_maps_refresh_succeeded
            and current_idx != self._runtime_active_map_index
        ):
            # An older geometry download must not replace a newer MAPL read.
            self._invalidate_runtime_map_identity()
        known_map_indices = set(_app_map_index_hints(payload))
        map_hints_authoritative = _app_map_hints_are_authoritative(
            payload,
            refresh_succeeded=True,
        )
        if map_hints_authoritative:
            self._pending_preference_confirmations = (
                retain_preference_confirmations_for_maps(
                    getattr(self, "_pending_preference_confirmations", []),
                    sorted(known_map_indices),
                    observed_after=now,
                )
            )
        if map_hints_authoritative and (
            not previous_map_hints_authoritative
            or known_map_indices != previous_map_indices
        ):
            self._invalidate_schedule_map_hint()
        if current_idx is not None:
            if self.selected_map_index != current_idx:
                self._invalidate_schedule_map_hint()
            if (
                self.selected_map_index is not None
                and self.selected_map_index != current_idx
            ):
                self.selected_contour_id = None
                self.selected_zone_id = None
                self.selected_spot_id = None
                self.selected_maintenance_point_id = None
            self.selected_map_index = current_idx
        elif (
            self.selected_map_index is not None
            and map_hints_authoritative
            and self.selected_map_index not in known_map_indices
        ):
            self._invalidate_schedule_map_hint()
            self.selected_map_index = None
            self.selected_contour_id = None
            self.selected_zone_id = None
            self.selected_spot_id = None
            self.selected_maintenance_point_id = None
        return payload

    async def async_refresh_weather_protection(
        self,
        *,
        force: bool = False,
        source: str = "weather_protection_auto",
    ) -> dict[str, Any] | None:
        """Refresh the mower-native settings record and rain-delay state."""
        async with self._device_settings_write_lock:
            return await self._async_refresh_device_settings_unlocked(
                force=force,
                source=source,
                use_weather_alias=True,
                return_stale_on_failure=True,
            )

    async def _async_refresh_device_settings_unlocked(
        self,
        *,
        force: bool,
        source: str,
        use_weather_alias: bool,
        return_stale_on_failure: bool,
    ) -> dict[str, Any] | None:
        """Refresh CFG while the caller owns the settings lock."""
        now = datetime.now(UTC)
        if (
            not force
            and self.weather_protection is not None
            and self.weather_protection_refreshed_at is not None
            and now - self.weather_protection_refreshed_at
            < WEATHER_PROTECTION_REFRESH_INTERVAL
        ):
            return self.weather_protection

        try:
            read_settings = (
                self.client.async_get_weather_protection
                if use_weather_alias
                else self.client.async_get_device_settings
            )
            device_settings = await read_settings(include_raw=False)
        except Exception as err:  # noqa: BLE001 - best-effort extra metadata
            _LOGGER.debug("Failed to refresh device settings: %s", err)
            self.weather_protection_refreshed_at = None
            return self.weather_protection if return_stale_on_failure else None

        if not _device_settings_read_succeeded(device_settings):
            _LOGGER.debug("Device settings refresh returned no successful CFG read")
            self.weather_protection_refreshed_at = None
            return self.weather_protection if return_stale_on_failure else None

        payload = dict(device_settings)
        payload.setdefault("captured_at", now.isoformat())
        payload["source"] = source
        self.device_settings = payload
        self.weather_protection = payload
        self.weather_protection_refreshed_at = now
        return payload

    async def async_refresh_device_settings(
        self,
        *,
        force: bool = False,
        source: str = "device_settings_auto",
    ) -> dict[str, Any] | None:
        """Expose the canonical name for the shared CFG settings refresh."""
        async with self._device_settings_write_lock:
            return await self._async_refresh_device_settings_unlocked(
                force=force,
                source=source,
                use_weather_alias=False,
                return_stale_on_failure=False,
            )

    async def async_capture_weather_protection(self) -> dict[str, Any]:
        """Capture the historical weather probe under the settings lock."""
        async with self._device_settings_write_lock:
            payload = await self.client.async_get_weather_protection(
                include_raw=False,
            )
            payload.setdefault("captured_at", datetime.now(UTC).isoformat())
            self.last_weather_probe_result = payload
            if _device_settings_read_succeeded(payload):
                self._cache_device_settings(payload, source="weather_probe")
            else:
                self.async_update_listeners()
            return payload

    def _cache_device_settings(
        self,
        settings: Mapping[str, Any],
        *,
        source: str,
    ) -> dict[str, Any]:
        """Publish one confirmed settings readback to every settings entity."""
        now = datetime.now(UTC)
        payload = dict(settings)
        payload["captured_at"] = now.isoformat()
        payload["source"] = source
        self.device_settings = payload
        self.weather_protection = payload
        self.weather_protection_refreshed_at = now
        self.async_update_listeners()
        return payload

    async def async_set_charging_period(
        self,
        *,
        enabled: bool | None = None,
        start_minutes: int | None = None,
        end_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Persist and publish one confirmed charging-period update."""
        async with self._device_settings_write_lock:
            settings = await self.client.async_set_charging_period(
                enabled=enabled,
                start_minutes=start_minutes,
                end_minutes=end_minutes,
            )
            return self._cache_device_settings(
                settings,
                source="charging_period_write",
            )

    async def async_set_do_not_disturb(
        self,
        *,
        enabled: bool | None = None,
        start_minutes: int | None = None,
        end_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Persist and publish one confirmed Do Not Disturb update."""
        async with self._device_settings_write_lock:
            settings = await self.client.async_set_do_not_disturb(
                enabled=enabled,
                start_minutes=start_minutes,
                end_minutes=end_minutes,
            )
            return self._cache_device_settings(
                settings,
                source="do_not_disturb_write",
            )

    async def async_set_rain_protection(
        self,
        *,
        enabled: bool | None = None,
        delay_hours: int | None = None,
    ) -> dict[str, Any]:
        """Persist and publish one confirmed rain-protection update."""
        async with self._device_settings_write_lock:
            settings = await self.client.async_set_rain_protection(
                enabled=enabled,
                delay_hours=delay_hours,
            )
            return self._cache_device_settings(
                settings,
                source="rain_protection_write",
            )

    async def async_set_anti_theft_settings(
        self,
        *,
        lift_alarm_enabled: bool | None = None,
        off_map_alarm_enabled: bool | None = None,
        real_time_location_enabled: bool | None = None,
        pin_check_before_power_off_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Persist and publish one confirmed anti-theft update."""
        async with self._device_settings_write_lock:
            settings = await self.client.async_set_anti_theft_settings(
                lift_alarm_enabled=lift_alarm_enabled,
                off_map_alarm_enabled=off_map_alarm_enabled,
                real_time_location_enabled=real_time_location_enabled,
                pin_check_before_power_off_enabled=pin_check_before_power_off_enabled,
            )
            return self._cache_device_settings(
                settings,
                source="anti_theft_settings_write",
            )

    async def async_refresh_maintenance_status(
        self,
        *,
        force: bool = False,
        source: str = "maintenance_auto",
    ) -> dict[str, Any] | None:
        """Refresh cached read-only maintenance counter state."""
        now = datetime.now(UTC)
        if (
            not force
            and self.maintenance_status is not None
            and self.maintenance_status_refreshed_at is not None
            and now - self.maintenance_status_refreshed_at
            < MAINTENANCE_REFRESH_INTERVAL
        ):
            return self.maintenance_status

        try:
            maintenance_status = await self.client.async_get_maintenance_status(
                include_raw=False,
            )
        except Exception as err:  # noqa: BLE001 - best-effort extra metadata
            _LOGGER.debug("Failed to refresh maintenance status: %s", err)
            self.maintenance_status_refreshed_at = None
            return self.maintenance_status

        payload = dict(maintenance_status)
        payload.setdefault("captured_at", now.isoformat())
        payload["source"] = source
        self.maintenance_status = payload
        self.maintenance_status_refreshed_at = now
        return payload

    async def async_refresh_work_log_totals(
        self,
        *,
        force: bool = False,
    ) -> DreameLawnMowerWorkLogTotals | None:
        """Refresh cached mower-owned lifetime work-log totals."""
        now = datetime.now(UTC)
        if (
            not force
            and self.work_log_totals is not None
            and self.work_log_totals_refreshed_at is not None
            and now - self.work_log_totals_refreshed_at
            < WORK_LOG_TOTALS_REFRESH_INTERVAL
        ):
            return self.work_log_totals

        try:
            totals = await self.client.async_get_work_log_totals()
        except Exception as err:  # noqa: BLE001 - best-effort extra metadata
            _LOGGER.debug("Failed to refresh work-log totals: %s", err)
            self.work_log_totals_refreshed_at = None
            return self.work_log_totals

        self.work_log_totals = totals
        self.work_log_totals_refreshed_at = now
        return totals

    async def async_refresh_zone_mowing_sessions(
        self,
        *,
        force: bool = False,
    ) -> ZoneMowingHistory | None:
        """Refresh per-zone outcomes of recent sessions, reusing read summaries."""
        now = datetime.now(UTC)
        if (
            not force
            and self.zone_mowing_sessions is not None
            and self.zone_mowing_sessions_refreshed_at is not None
            and now - self.zone_mowing_sessions_refreshed_at
            < (ZONE_MOWING_HISTORY_REFRESH_INTERVAL
               if self.zone_mowing_sessions.complete else timedelta(seconds=30))
        ):
            self.client._charger_history = self.zone_mowing_sessions
            return self.zone_mowing_sessions

        try:
            sessions = await async_get_zone_mowing_records(
                self.client, known=self.zone_mowing_sessions
            )
        except Exception as err:  # noqa: BLE001 - best-effort extra metadata
            _LOGGER.debug("Failed to refresh zone mowing history: %s", err)
            # Keep every cached field (stations, zone geometry) and only mark
            # the history unavailable.
            self.zone_mowing_sessions = (
                dataclasses.replace(self.zone_mowing_sessions, history_available=False)
                if self.zone_mowing_sessions is not None
                else ZoneMowingHistory(history_available=False)
            )
            self.zone_mowing_sessions_refreshed_at = now
            self.client._charger_history = self.zone_mowing_sessions
            return self.zone_mowing_sessions

        self.zone_mowing_sessions = sessions
        self.zone_mowing_sessions_refreshed_at = now
        self.client._charger_history = sessions
        return sessions

    async def async_refresh_voice_settings(
        self,
        *,
        force: bool = False,
        source: str = "voice_settings_auto",
    ) -> dict[str, Any] | None:
        """Refresh cached voice/language settings without failing the main poll."""
        now = datetime.now(UTC)
        if (
            not force
            and self.voice_settings is not None
            and self.voice_settings_refreshed_at is not None
            and now - self.voice_settings_refreshed_at < VOICE_SETTINGS_REFRESH_INTERVAL
        ):
            return self.voice_settings

        try:
            voice_settings = await self.client.async_get_voice_settings(
                include_raw=False
            )
        except Exception as err:  # noqa: BLE001 - best-effort extra metadata
            _LOGGER.debug("Failed to refresh voice settings: %s", err)
            self.voice_settings_refreshed_at = None
            return self.voice_settings

        payload = {
            "captured_at": now.isoformat(),
            "source": source,
            "voice_settings": voice_settings,
        }
        self.voice_settings = payload
        self.voice_settings_refreshed_at = now
        return payload

    async def async_switch_current_map(self, map_index: int) -> None:
        """Switch the active mower map and refresh all map-scoped state."""
        self._invalidate_runtime_map_identity()
        if not hasattr(self, "_runtime_map_identity_lock"):
            self._runtime_map_identity_lock = asyncio.Lock()
        if not hasattr(self, "_device_refresh_lock"):
            self._device_refresh_lock = asyncio.Lock()
        async with self._runtime_map_identity_lock:
            async with self._device_refresh_lock:
                try:
                    await self.client.async_switch_current_map(map_index)
                finally:
                    # Expire outcomes even when the command's response is lost.
                    self._invalidate_runtime_map_identity()
        if self.selected_map_index != map_index:
            self._invalidate_schedule_map_hint()
        self.selected_map_index = map_index
        self.selected_contour_id = None
        self.selected_zone_id = None
        self.selected_spot_id = None
        self.selected_maintenance_point_id = None
        await self.async_request_refresh()
        await self.async_refresh_app_maps(
            force=True,
            source="app_maps_switch_current_map",
        )
        await self.async_refresh_vector_map_details(
            force=True,
            source="vector_map_switch_current_map",
        )
        self.async_update_listeners()

    async def async_cancel_current_task(self) -> bool:
        """End the current mower task without docking and refresh its state."""
        if not hasattr(self, "_runtime_map_identity_lock"):
            self._runtime_map_identity_lock = asyncio.Lock()
        if not hasattr(self, "_device_refresh_lock"):
            self._device_refresh_lock = asyncio.Lock()
        async with self._runtime_map_identity_lock:
            async with self._device_refresh_lock:
                cancelled = await self.client.async_cancel_current_task()
                self._invalidate_runtime_map_identity()
        await self.async_request_refresh()
        self.async_update_listeners()
        return cancelled

    def _invalidate_schedule_map_hint(self) -> None:
        """Expire schedule selection tied to the previous active map."""
        self.schedules_refreshed_at = None
        getattr(self, "_pending_schedule_status_active_indices", set()).clear()
        schedules = getattr(self, "schedules", None)
        if isinstance(schedules, dict):
            schedules.pop("active_schedule_version", None)
            schedules.pop("active_schedule_index", None)
            schedules.pop("current_task", None)
            schedules["active_selection_available"] = False
            entries = schedules.get("schedules")
            if isinstance(entries, Sequence) and not isinstance(
                entries,
                str | bytes | bytearray,
            ):
                schedules["schedules"] = [
                    entry
                    for entry in entries
                    if not isinstance(entry, Mapping) or entry.get("idx") is not None
                ]
        pending_active_indices = getattr(
            self,
            "_pending_schedule_upload_active_indices",
            None,
        )
        if pending_active_indices is not None:
            pending_active_indices.clear()

    async def _async_stop_owned_tasks(self) -> None:
        """Stop coordinator-owned work without draining vendor metadata."""
        self._shutting_down = True
        if self.mowing_automation is not None:
            await self.mowing_automation.async_close()
        if self.managed_mowing is not None:
            await self.managed_mowing.async_close()
        self._cancel_metadata_refresh()
        photo_owner = getattr(self, "_real_scene_owner", None)
        if photo_owner is not None:
            await photo_owner.async_close()
        await self._async_shutdown_connectivity_recovery()
        self._client_update_pending = False
        self.client.set_update_callback(None)
        task = self._client_update_task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            done, pending = await asyncio.wait(
                {task},
                timeout=CLIENT_UPDATE_SHUTDOWN_GRACE_SECONDS,
            )
            if done:
                with suppress(asyncio.CancelledError):
                    task.result()
                if self._client_update_task is task:
                    self._client_update_task = None
            if pending:
                _LOGGER.warning(
                    "Continuing mower shutdown while a cancelled realtime "
                    "update finishes in the background."
                )
        await async_flush_restart_preview(self)

    async def _async_stop_owned_tasks_serialized(self) -> None:
        """Serialize shutdown ownership across stop and config-entry unload."""
        lock = getattr(self, "_owned_tasks_shutdown_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._owned_tasks_shutdown_lock = lock
        async with lock:
            if not getattr(self, "_base_shutdown_complete", False):
                await super().async_shutdown()
                self._base_shutdown_complete = True
            await self._async_stop_owned_tasks()
            checkpoint = getattr(self, "observation_checkpoint", None)
            if checkpoint is not None:
                await checkpoint.async_close()
            history = getattr(self, "task_history", None)
            if history is not None:
                await history.async_close()

    async def async_shutdown_for_home_assistant_stop(self) -> None:
        """Stop owned work and close the client without draining metadata."""
        self._home_assistant_stopping = True
        await self._async_cancel_metadata_shutdown_close()
        await self._async_stop_owned_tasks_serialized()
        await self._async_close_client()

    async def _async_close_client(self) -> None:
        """Close the client through one shared shutdown owner."""
        close_task: asyncio.Task[None] | None = getattr(
            self, "_client_close_task", None
        )
        if close_task is None or close_task.done():
            close_task = asyncio.create_task(
                self.client.async_close(),
                name=f"{DOMAIN}-client-shutdown",
            )
            self._client_close_task = close_task
        try:
            await asyncio.shield(close_task)
        finally:
            if self._client_close_task is close_task and close_task.done():
                self._client_close_task = None

    async def _async_close_client_for_unload(self) -> None:
        """Close the client unless the Home Assistant stop path owns shutdown."""
        if getattr(self, "_home_assistant_stopping", False):
            return
        await self._async_close_client()

    async def async_shutdown(self) -> None:
        """Disconnect client resources."""
        await self._async_stop_owned_tasks_serialized()
        if getattr(self, "_home_assistant_stopping", False):
            return
        if await self._async_drain_metadata_for_shutdown() and not getattr(
            self,
            "_home_assistant_stopping",
            False,
        ):
            await self._async_close_client_for_unload()


def _app_map_index_hints(app_maps: Mapping[str, Any] | None) -> list[int]:
    """Return known app map ids in display order for batch settings alignment."""
    maps = app_maps.get("maps") if isinstance(app_maps, Mapping) else None
    if not isinstance(maps, Sequence) or isinstance(maps, str | bytes | bytearray):
        return []

    indices: list[int] = []
    for entry in maps:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("created") is False:
            continue
        index = entry.get("idx")
        if not isinstance(index, int) or index < 0 or index in indices:
            continue
        indices.append(index)
    return indices


def _app_map_slot_index_hints(app_maps: Mapping[str, Any] | None) -> list[int]:
    """Return every app map slot id for full SETTINGS-array alignment."""
    if not isinstance(app_maps, Mapping) or app_maps.get("map_list_valid") is not True:
        return []
    maps = app_maps.get("maps") if isinstance(app_maps, Mapping) else None
    if not isinstance(maps, Sequence) or isinstance(maps, str | bytes | bytearray):
        return []

    indices: list[int] = []
    for entry in maps:
        if not isinstance(entry, Mapping):
            return []
        index = entry.get("idx")
        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or index < 0
            or index in indices
        ):
            return []
        indices.append(index)
    return indices


def _app_preference_map_index_hints(
    app_maps: Mapping[str, Any] | None,
) -> tuple[list[int], list[int]]:
    """Return created and full slot hints only from one authoritative MAPL."""
    maps = app_maps.get("maps") if isinstance(app_maps, Mapping) else None
    if not isinstance(maps, Sequence) or isinstance(maps, str | bytes | bytearray):
        return [], []
    slot_indices = _app_map_slot_index_hints(app_maps)
    if len(slot_indices) != len(maps):
        return [], []
    created_indices = [
        index
        for index, entry in zip(slot_indices, maps, strict=True)
        if isinstance(entry, Mapping) and entry.get("created") is not False
    ]
    return created_indices, slot_indices


def _app_map_hints_are_authoritative(
    app_maps: Mapping[str, Any] | None,
    *,
    refresh_succeeded: bool,
) -> bool:
    """Return whether an empty map list is a confirmed, current result."""
    if not refresh_succeeded or not isinstance(app_maps, Mapping):
        return False
    maps = app_maps.get("maps")
    return (
        app_maps.get("map_list_valid") is True
        and isinstance(maps, Sequence)
        and not isinstance(maps, str | bytes | bytearray)
    )


def _schedule_expected_indices(
    existing: Mapping[str, Any] | None,
    incoming: Mapping[str, Any],
    known_map_indices: Sequence[int],
    *,
    map_hints_authoritative: bool,
) -> list[int]:
    """Return authoritative or conservatively discovered schedule slot ids."""
    if map_hints_authoritative:
        return [-1, *known_map_indices]

    indices = [-1, *known_map_indices]
    for payload in (existing, incoming):
        schedules = payload.get("schedules") if isinstance(payload, Mapping) else None
        if not isinstance(schedules, Sequence) or isinstance(
            schedules,
            str | bytes | bytearray,
        ):
            continue
        for schedule in schedules:
            index = schedule.get("idx") if isinstance(schedule, Mapping) else None
            if (
                isinstance(index, int)
                and not isinstance(index, bool)
                and index >= 0
                and index not in indices
            ):
                indices.append(index)
    return indices


def _usable_schedule_indices(payload: Mapping[str, Any]) -> list[int]:
    """Return writable slots read authoritatively in one action payload."""
    schedules = payload.get("schedules")
    if not isinstance(schedules, Sequence):
        return []
    return [
        index
        for schedule in schedules
        if isinstance(schedule, Mapping)
        and schedule_entry_has_usable_data(schedule)
        and isinstance((index := schedule.get("idx")), int)
        and not isinstance(index, bool)
    ]


def _schedule_payload_has_active_selection(
    payload: Mapping[str, Any] | None,
) -> bool:
    """Return whether the cache identifies the effective schedule version."""
    if not isinstance(payload, Mapping):
        return False
    current_task = payload.get("current_task")
    if isinstance(current_task, Mapping):
        version = current_task.get("version")
        if isinstance(version, int) and not isinstance(version, bool):
            return True
    version = payload.get("active_schedule_version")
    return isinstance(version, int) and not isinstance(version, bool)


def _discard_stale_batch_schedule(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Return a non-publishable batch result after its map hint changed."""
    normalized = dict(payload)
    normalized["available"] = False
    normalized["schedules"] = []
    normalized.pop("active_schedule_version", None)
    normalized.pop("active_schedule_index", None)
    normalized.pop("current_task", None)
    errors = payload.get("errors")
    normalized["errors"] = [
        *(
            errors
            if isinstance(errors, Sequence)
            and not isinstance(errors, str | bytes | bytearray)
            else []
        ),
        {
            "stage": "schedule",
            "error": "active map changed during batch read",
        },
    ]
    return normalized


def _schedule_write_version(result: Mapping[str, Any]) -> int | None:
    """Return the writable version confirmed by a schedule write."""
    version = result.get("version")
    return (
        version if isinstance(version, int) and not isinstance(version, bool) else None
    )
