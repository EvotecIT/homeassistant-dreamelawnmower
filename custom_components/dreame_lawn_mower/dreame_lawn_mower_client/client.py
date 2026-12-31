"""Async-friendly reusable mower client."""

from __future__ import annotations

import asyncio
import hashlib as hashlib
import html as html
import json as json
import logging as _logging
import math as math
import re as re
import threading as _threading
import time
import typing as _typing
import urllib as urllib
from collections.abc import Mapping, Sequence
from dataclasses import replace as replace
from datetime import UTC as UTC
from datetime import datetime as datetime
from io import BytesIO as BytesIO
from typing import Any

from aiohttp import ClientSession as _ClientSession
from requests.exceptions import Timeout as _RequestsTimeout

if _typing.TYPE_CHECKING:
    from .device import DreameMowerDevice
    from .zone_mowing_history import ZoneMowingHistory

from . import client_camera as _client_camera
from . import client_constants as _client_constants
from . import client_helpers as _client_helpers
from . import task_confirmation as _task_confirmation
from .app_protocol import (
    MOWER_BLUETOOTH_PROPERTY_KEY as MOWER_BLUETOOTH_PROPERTY_KEY,
)
from .app_protocol import MOWER_ERROR_PROPERTY_KEY as MOWER_ERROR_PROPERTY_KEY
from .app_protocol import MOWER_PROPERTY_HINTS as MOWER_PROPERTY_HINTS
from .app_protocol import (
    MOWER_RAW_STATUS_PROPERTY_KEY as MOWER_RAW_STATUS_PROPERTY_KEY,
)
from .app_protocol import (
    MOWER_RUNTIME_STATUS_PROPERTY_KEY as MOWER_RUNTIME_STATUS_PROPERTY_KEY,
)
from .app_protocol import MOWER_STATE_PROPERTY_KEY as MOWER_STATE_PROPERTY_KEY
from .app_protocol import MOWER_TASK_PROPERTY_KEY as MOWER_TASK_PROPERTY_KEY
from .app_protocol import decode_mower_status_blob as decode_mower_status_blob
from .app_protocol import decode_mower_task_status as decode_mower_task_status
from .app_protocol import key_definition_label as key_definition_label
from .app_protocol import mower_error_label as mower_error_label
from .app_protocol import mower_property_hint as mower_property_hint
from .app_protocol import mower_realtime_property_name as mower_realtime_property_name
from .app_protocol import mower_state_key as mower_state_key
from .app_protocol import mower_state_label as mower_state_label
from .batch_device_data import (
    decode_batch_mowing_preferences as decode_batch_mowing_preferences,
)
from .batch_device_data import decode_batch_ota_info as decode_batch_ota_info
from .batch_device_data import (
    decode_batch_schedule_payload as decode_batch_schedule_payload,
)
from .client_camera import _DreameLawnMowerCameraMixin
from .client_constants import (
    REMOTE_CONTROL_MAX_ROTATION as REMOTE_CONTROL_MAX_ROTATION,
)
from .client_constants import (
    REMOTE_CONTROL_MAX_VELOCITY as REMOTE_CONTROL_MAX_VELOCITY,
)
from .client_constants import VOICE_LANGUAGE_CODES as VOICE_LANGUAGE_CODES
from .client_constants import (
    VOICE_LANGUAGE_INDEX_TO_CODE as VOICE_LANGUAGE_INDEX_TO_CODE,
)
from .client_constants import (
    VOICE_LANGUAGE_INDEX_TO_LABEL as VOICE_LANGUAGE_INDEX_TO_LABEL,
)
from .client_constants import (
    VOICE_LANGUAGE_LABEL_TO_INDEX as VOICE_LANGUAGE_LABEL_TO_INDEX,
)
from .client_constants import VOICE_LANGUAGE_LABELS as VOICE_LANGUAGE_LABELS
from .client_constants import VOICE_PROMPT_FIELDS as VOICE_PROMPT_FIELDS
from .client_core import _DreameLawnMowerClientCoreMixin
from .client_core_helpers import (
    _FIRMWARE_DESCRIPTION_METADATA_KEYS as _FIRMWARE_DESCRIPTION_METADATA_KEYS,
)
from .client_core_helpers import (
    _FIRMWARE_DESCRIPTION_PREFERRED_KEYS as _FIRMWARE_DESCRIPTION_PREFERRED_KEYS,
)
from .client_core_helpers import async_discover_devices as _async_discover_devices
from .client_device_settings import _DreameLawnMowerClientDeviceSettingsMixin
from .client_maps import _DreameLawnMowerClientMapsMixin
from .client_schedules import (
    SCHEDULE_READ_TIMEOUT_SECONDS as _SCHEDULE_READ_TIMEOUT_SECONDS,
)
from .client_schedules import _DreameLawnMowerClientSchedulesMixin
from .client_settings import _DreameLawnMowerClientSettingsMixin
from .client_task_control import map_scoped_task_control as _map_scoped_task_control
from .client_task_control import require_task_map_index as _require_task_map_index
from .client_task_control import serialized_task_control as _serialized_task_control
from .client_tracking import _DreameLawnMowerClientTrackingMixin
from .cloud_session import DreameCloudSession as _DreameCloudSession
from .deadline import DeadlineExceededError as DeadlineExceededError
from .deadline import run_with_deadline as run_with_deadline
from .debug_ota_catalog import (
    normalize_debug_ota_catalog_payload as normalize_debug_ota_catalog_payload,
)
from .docking import SESSION_STATES_TO_END as _SESSION_STATES_TO_END
from .docking import async_stop_then_dock
from .exceptions import (
    DeviceCommandRejectedException as _DeviceCommandRejectedException,
)
from .exceptions import DeviceException as DeviceException
from .exceptions import (
    DreameLawnMowerAuthError as DreameLawnMowerAuthError,
)
from .exceptions import (
    DreameLawnMowerCommandRejectedError as _DreameLawnMowerCommandRejectedError,
)
from .exceptions import (
    DreameLawnMowerConnectionError as DreameLawnMowerConnectionError,
)
from .exceptions import DreameLawnMowerError as DreameLawnMowerError
from .exceptions import (
    DreameLawnMowerTwoFactorRequiredError as DreameLawnMowerTwoFactorRequiredError,
)
from .exceptions import InvalidActionException as InvalidActionException
from .exceptions import MowingAdmissionRevokedError as _MowingAdmissionRevokedError
from .maintenance import CMS_GET_REQUEST as CMS_GET_REQUEST
from .maintenance import build_cms_set_request as build_cms_set_request
from .maintenance import maintenance_item_status as maintenance_item_status
from .maintenance import (
    maintenance_status_from_app_data as maintenance_status_from_app_data,
)
from .maintenance import reset_cms_counter as reset_cms_counter
from .map_probe import MAP_HISTORY_PROPERTY_KEYS as MAP_HISTORY_PROPERTY_KEYS
from .map_probe import MAP_PROBE_PROPERTY_KEYS as MAP_PROBE_PROPERTY_KEYS
from .map_probe import (
    build_cloud_property_summary as build_cloud_property_summary,
)
from .map_probe import build_map_probe_payload as build_map_probe_payload
from .models import (
    SUPPORTED_ACCOUNT_TYPES,
    DreameLawnMowerDescriptor,
    DreameLawnMowerFirmwareUpdateSupport,
    DreameLawnMowerMapSummary,
    DreameLawnMowerMapView,
    DreameLawnMowerRemoteControlSupport,
    DreameLawnMowerSnapshot,
    DreameLawnMowerStatusBlob,
    display_name_for_model,
)
from .models import descriptor_from_cloud_record as descriptor_from_cloud_record
from .models import (
    firmware_update_support_from_device as firmware_update_support_from_device,
)
from .models import map_diagnostics_from_device as map_diagnostics_from_device
from .models import map_summary_from_map_data as map_summary_from_map_data
from .models import remote_control_block_reason as remote_control_block_reason
from .models import remote_control_state_safe as remote_control_state_safe
from .models import snapshot_from_device as snapshot_from_device
from .movement_safety import (
    stationary_movement_block_reason as _stationary_movement_block_reason,
)
from .mowing_preferences import (
    MOWING_PREFERENCE_MODE_FIELD as MOWING_PREFERENCE_MODE_FIELD,
)
from .mowing_preferences import (
    MOWING_PREFERENCE_PROPERTY_KEY as MOWING_PREFERENCE_PROPERTY_KEY,
)
from .mowing_preferences import (
    apply_mowing_preference_changes as apply_mowing_preference_changes,
)
from .mowing_preferences import (
    decode_mowing_preference_payload as decode_mowing_preference_payload,
)
from .mowing_preferences import (
    encode_mowing_preference_payload as encode_mowing_preference_payload,
)
from .mowing_preferences import (
    mowing_preference_mode_name as mowing_preference_mode_name,
)
from .mowing_preferences import (
    normalize_mowing_preference_mode as normalize_mowing_preference_mode,
)
from .mowing_preferences import (
    summarize_mowing_preference_info as summarize_mowing_preference_info,
)
from .mowing_tasks import MOWING_TASK_EDGE as _MOWING_TASK_EDGE
from .mowing_tasks import MOWING_TASK_SPOT as _MOWING_TASK_SPOT
from .mowing_tasks import MOWING_TASK_ZONE as _MOWING_TASK_ZONE
from .mowing_tasks import MowingTaskResponseError as MowingTaskResponseError
from .mowing_tasks import build_edge_mowing_request as build_edge_mowing_request
from .mowing_tasks import build_spot_mowing_request as build_spot_mowing_request
from .mowing_tasks import build_zone_mowing_request as build_zone_mowing_request
from .mowing_tasks import (
    ensure_mowing_task_succeeded as ensure_mowing_task_succeeded,
)
from .payload_utils import _as_optional_text as _as_optional_text
from .payload_utils import _json_safe as _json_safe
from .payload_utils import _lower_enum_name as _lower_enum_name
from .point_cloud import (
    DEFAULT_POINT_CLOUD_MAX_BYTES,
    DreameLawnMowerPointCloudDownload,
    DreameLawnMowerPointCloudError,
)
from .point_cloud import parse_pcd_metadata as parse_pcd_metadata
from .point_cloud_policy import (
    _POINT_CLOUD_CLOUD_SETUP_TIMEOUT_SECONDS,
    _POINT_CLOUD_GENERATION_PREFLIGHT_BUDGET_SECONDS,
    _POINT_CLOUD_STORED_PREFLIGHT_BUDGET_SECONDS,
)
from .point_cloud_trace import PointCloudTrace as _PointCloudTrace
from .point_cloud_trace import active_point_cloud_trace as _active_point_cloud_trace
from .position_tracking import MowerPositionTracker as _MowerPositionTracker
from .runtime_state import RESUME_MOWING_REQUEST as RESUME_MOWING_REQUEST
from .runtime_state import (
    snapshot_session_control_state,
    snapshot_with_cloud_presence,
    snapshot_with_heartbeat_task_state,
)
from .schedule import EMPTY_SCHEDULE_VERSION as EMPTY_SCHEDULE_VERSION
from .schedule import (
    SCHEDULE_CHUNK_SIZE,
)
from .schedule import (
    build_schedule_enable_status_request as build_schedule_enable_status_request,
)
from .schedule import (
    build_schedule_upload_requests as build_schedule_upload_requests,
)
from .schedule import decode_schedule_payload_text as decode_schedule_payload_text
from .schedule import encode_schedule_payload_text as encode_schedule_payload_text
from .schedule import schedule_task_summary as schedule_task_summary
from .schedule_start import scheduled_admission as _scheduled_admission
from .schedule_start import scheduled_fault_clear as _scheduled_fault_clear
from .vector_map import parse_batch_vector_map as parse_batch_vector_map
from .vector_map import render_vector_map_png as render_vector_map_png
from .vector_map import vector_map_to_details as vector_map_to_details
from .vector_map import vector_map_to_summary as vector_map_to_summary

if _typing.TYPE_CHECKING:
    from .client_mqtt_connection import NativeMqttConnection as _NativeMqttConnection
    from .client_update_scheduler import NativeDeviceUpdates as _NativeDeviceUpdates
    from .device_property_read import LidaxRemoteControlRead, LidaxVideoStateRead
    from .map_visuals import MapRenderStyle
    from .models import DreameLawnMowerCameraFeatureSupport as _CameraFeatureSupport
    from .models import DreameLawnMowerCameraStreamRuntimeInputs as _CameraRuntimeInputs
    from .mowing_map import MowingMapScene
    from .work_log import DreameLawnMowerWorkLogTotals

_CLOUD_PRESENCE_REFRESH_INTERVAL = _client_constants.CLOUD_PRESENCE_REFRESH_INTERVAL
_DEVICE_DISCONNECT_TIMEOUT_SECONDS = 2.0
_CLOUD_DEVICE_INFO_TIMEOUT_SECONDS = 20.0
_LOGGER = _logging.getLogger(__name__)

_app_action_data = _client_helpers._app_action_data
_app_map_area_label = _client_helpers._app_map_area_label
_app_map_coordinate_entries = _client_helpers._app_map_coordinate_entries
_app_map_coordinate_sets = _client_helpers._app_map_coordinate_sets
_app_map_entry_label = _client_helpers._app_map_entry_label
_app_map_entry_view_metadata = _client_helpers._app_map_entry_view_metadata
_app_map_label_font = _client_helpers._app_map_label_font
_app_map_objects_view_metadata = _client_helpers._app_map_objects_view_metadata
_app_map_payload_summary = _client_helpers._app_map_payload_summary
_app_map_points = _client_helpers._app_map_points
_app_map_polygon_center = _client_helpers._app_map_polygon_center
_app_map_view_details = _client_helpers._app_map_view_details
_app_map_view_summary = _client_helpers._app_map_view_summary
_app_maps_view_metadata = _client_helpers._app_maps_view_metadata
_app_object_extension = _client_helpers._app_object_extension
_as_optional_int = _client_helpers._as_optional_int
_batch_ota_keys = _client_helpers._batch_ota_keys
_batch_schedule_keys = _client_helpers._batch_schedule_keys
_batch_settings_keys = _client_helpers._batch_settings_keys
_coordinate_path_length_m = _client_helpers._coordinate_path_length_m
_debug_ota_model_name = _client_helpers._debug_ota_model_name
_dedupe_ints = _client_helpers._dedupe_ints
_device_list_records = _client_helpers._device_list_records
_download_point_cloud_content = _client_helpers._download_point_cloud_content
_draw_app_map_label = _client_helpers._draw_app_map_label
_epoch_to_iso = _client_helpers._epoch_to_iso
_firmware_description_parts = _client_helpers._firmware_description_parts
_firmware_description_text = _client_helpers._firmware_description_text
_HttpsOnlyPointCloudRedirectHandler = (
    _client_helpers._HttpsOnlyPointCloudRedirectHandler
)
_key_define_from_device_list_page = _client_helpers._key_define_from_device_list_page
_key_define_from_mapping = _client_helpers._key_define_from_mapping
_map_view_current_app_map_index = _client_helpers._map_view_current_app_map_index
_map_view_has_live_path = _client_helpers._map_view_has_live_path
_merge_error_text = _client_helpers._merge_error_text
_mowing_preference_map_overview = _client_helpers._mowing_preference_map_overview
_mowing_preference_overview = _client_helpers._mowing_preference_overview
_normalize_app_map_entries = _client_helpers._normalize_app_map_entries
_normalize_app_map_label_scale = _client_helpers._normalize_app_map_label_scale
_normalize_cloud_firmware_check = _client_helpers._normalize_cloud_firmware_check
_normalize_firmware_description_text = (
    _client_helpers._normalize_firmware_description_text
)
_normalize_voice_prompt_flags = _client_helpers._normalize_voice_prompt_flags
_open_point_cloud_response = _client_helpers._open_point_cloud_response
_operation_property_summary = _client_helpers._operation_property_summary
_operation_short_preview = _client_helpers._operation_short_preview
_operation_snapshot_summary = _client_helpers._operation_snapshot_summary
_operation_value_type = _client_helpers._operation_value_type
_parse_firmware_description = _client_helpers._parse_firmware_description
_point_cloud_action_data = _client_helpers._point_cloud_action_data
_point_cloud_download_url = _client_helpers._point_cloud_download_url
_point_cloud_object_name = _client_helpers._point_cloud_object_name
_positive_int = _client_helpers._positive_int
_property_entry_received_at = _client_helpers._property_entry_received_at
_rain_protect_end_time_timestamp = _client_helpers._rain_protect_end_time_timestamp
_render_app_map_payload_png = _client_helpers._render_app_map_payload_png
_runtime_blob_position = _client_helpers._runtime_blob_position
_schedule_entry_overview = _client_helpers._schedule_entry_overview
_schedule_plan_overview = _client_helpers._schedule_plan_overview
_schedule_upload_overview = _client_helpers._schedule_upload_overview
_schedule_week_tasks = _client_helpers._schedule_week_tasks
_select_app_map_payload = _client_helpers._select_app_map_payload
_set_point_cloud_response_timeout = _client_helpers._set_point_cloud_response_timeout
_setting_bool = _client_helpers._setting_bool
_sync_discover_devices = _client_helpers._sync_discover_devices
_validate_app_map_chunk_size = _client_helpers._validate_app_map_chunk_size
_validate_point_cloud_map_index = _client_helpers._validate_point_cloud_map_index
_validate_positive_number = _client_helpers._validate_positive_number
_validate_remote_control_step = _client_helpers._validate_remote_control_step
_voice_settings_summary = _client_helpers._voice_settings_summary
_weather_protection_active_summary = _client_helpers._weather_protection_active_summary
_weather_protection_summary = _client_helpers._weather_protection_summary
render_app_map_payload_png = _client_helpers.render_app_map_payload_png

_camera_stream_runtime_inputs_from_cloud_payload = (
    _client_camera._camera_stream_runtime_inputs_from_cloud_payload
)
_normalize_tx_p2p_info = _client_camera._normalize_tx_p2p_info

# The standalone ``dreame_lawn_mower_client.client`` wrapper republishes every
# non-private binding from this module. Preserve its historical camera exports
# while their implementation lives in the camera domain.
CAMERA_PROBE_PROPERTY_KEYS = _client_camera.CAMERA_PROBE_PROPERTY_KEYS
DreameLawnMowerCameraFeatureSupport = _client_camera.DreameLawnMowerCameraFeatureSupport
DreameLawnMowerCameraStreamRuntimeInputs = (
    _client_camera.DreameLawnMowerCameraStreamRuntimeInputs
)
build_camera_probe_payload = _client_camera.build_camera_probe_payload
build_operation_stage_diagnostics = _client_camera.build_operation_stage_diagnostics
camera_metadata_advertises_video = _client_camera.camera_metadata_advertises_video
camera_stream_block_reason = _client_camera.camera_stream_block_reason
derive_tx_video_app_credentials = _client_camera.derive_tx_video_app_credentials

_GENERIC_ACTIVE_TASK_CONFIRMATION_STATUSES = frozenset({"starting", "mowing", "paused"})
_ZONE_TASK_CONFIRMATION_STATUSES = _GENERIC_ACTIVE_TASK_CONFIRMATION_STATUSES | {
    "zone_cleaning",
    "segment_cleaning",
    "zone_cleaning_paused",
    "segment_cleaning_paused",
}
_EDGE_TASK_CONFIRMATION_STATUSES = _GENERIC_ACTIVE_TASK_CONFIRMATION_STATUSES | {
    "segment_cleaning",
    "zone_cleaning",
    "segment_cleaning_paused",
    "zone_cleaning_paused",
}
_SPOT_TASK_CONFIRMATION_STATUSES = _GENERIC_ACTIVE_TASK_CONFIRMATION_STATUSES | {
    "spot_cleaning",
    "spot_cleaning_paused",
}
_TARGETED_TASK_CONFIRMATION_OFFSETS_SECONDS = (0.5, 2.0, 5.0, 9.0, 12.0, 14.5)
_TARGETED_TASK_CONFIRMATION_TIMEOUT_SECONDS = 15.0
# Bounded wait while an acknowledged start drives from the station to its
# target; measured transits are well below this.
_TARGETED_TASK_TRANSIT_TIMEOUT_SECONDS = 120.0
_TARGETED_TASK_TRANSIT_POLL_SECONDS = 5.0
# Keep a read plus the polling delay below the queued-control admission budget.
_TARGETED_TASK_TRANSIT_READ_TIMEOUT_SECONDS = 5.0
_TASK_CANCEL_CONFIRMATION_TIMEOUT_SECONDS = 20.0
_TASK_CANCEL_CONFIRMATION_INITIAL_DELAY_SECONDS = 0.5
_TASK_CANCEL_CONFIRMATION_POLL_INTERVAL_SECONDS = 2.0
_TASK_CANCEL_CONFIRMATION_MAX_READS = 11


def _task_cancel_confirmation_deadline() -> float:
    """Return the end of a complete post-dispatch settlement window."""
    return time.monotonic() + _TASK_CANCEL_CONFIRMATION_TIMEOUT_SECONDS


_IDLE_ONLY_COMMAND_BLOCKED_STATES = frozenset({"repositioning"})


def _snapshot_blocks_idle_only_command(snapshot: DreameLawnMowerSnapshot) -> bool:
    """Return whether a snapshot is outside a safe stationary command state."""
    activity = str(getattr(snapshot, "activity", None) or "").casefold()
    state = str(getattr(snapshot, "state", None) or "").casefold()
    return bool(
        activity not in {"docked", "idle"}
        or state in _IDLE_ONLY_COMMAND_BLOCKED_STATES
    )


def _task_confirmation_key(snapshot: DreameLawnMowerSnapshot) -> tuple[Any, ...]:
    """Return native task identity that must change for a new targeted task."""
    return (
        getattr(snapshot, "task_status", None),
        getattr(snapshot, "task_operation", None),
        getattr(snapshot, "task_region_ids", None),
        getattr(snapshot, "task_area_ids", None),
    )


def _targeted_task_is_active(snapshot: DreameLawnMowerSnapshot) -> bool:
    """Return whether session or physical evidence confirms an active task."""
    return bool(
        getattr(snapshot, "mowing_session_active", None) is True
        or getattr(snapshot, "activity", None) in {"mowing", "paused"}
        or getattr(snapshot, "started", False)
        or getattr(snapshot, "mowing", False)
        or getattr(snapshot, "paused", False)
    )


def _snapshot_requires_task_cancel(snapshot: DreameLawnMowerSnapshot) -> bool:
    """Return whether authoritative or fallback fields still own a task."""
    if getattr(snapshot, "mowing_session_active", None) is True:
        return True
    physical_task_flags = bool(
        getattr(snapshot, "started", False)
        or getattr(snapshot, "mowing", False)
        or getattr(snapshot, "paused", False)
        or getattr(snapshot, "returning", False)
        or getattr(snapshot, "task_resumable", None) is True
    )
    station_evidence = bool(
        getattr(snapshot, "activity", None) == "docked"
        and (
            getattr(snapshot, "docked", False)
            or getattr(snapshot, "charging", False)
            or getattr(snapshot, "raw_docked", None) is True
        )
    )
    if (
        station_evidence
        and not physical_task_flags
        and not _snapshot_is_fast_mapping(snapshot)
    ):
        return False
    return bool(
        getattr(snapshot, "state", None) in _SESSION_STATES_TO_END
        or physical_task_flags
        or _snapshot_is_fast_mapping(snapshot)
    )


def _snapshot_is_fast_mapping(snapshot: DreameLawnMowerSnapshot) -> bool:
    """Return whether STOP would be translated into Return to Dock."""
    raw_attributes = getattr(snapshot, "raw_attributes", {})
    return bool(
        getattr(snapshot, "state", None) == "fast_mapping"
        or getattr(snapshot, "task_status", None) == "fast_mapping"
        or (
            isinstance(raw_attributes, Mapping)
            and raw_attributes.get("fast_mapping") is True
        )
    )


def _targeted_task_ids(
    snapshot: DreameLawnMowerSnapshot,
    expected_operation: int,
) -> tuple[int, ...] | None:
    """Return the native target ids owned by a targeted task operation."""
    if expected_operation == _MOWING_TASK_ZONE:
        return getattr(snapshot, "task_region_ids", None)
    if expected_operation == _MOWING_TASK_SPOT:
        return getattr(snapshot, "task_area_ids", None)
    return None


def _targeted_task_matches_preflight(
    snapshot: DreameLawnMowerSnapshot,
    expected_operation: int,
    *,
    requested_target_ids: frozenset[int] | None = None,
) -> bool:
    """Return whether an active snapshot already represents the requested task."""
    if not _targeted_task_is_active(snapshot):
        return False
    if getattr(snapshot, "task_operation", None) != expected_operation:
        return False
    if requested_target_ids is None:
        return True
    task_target_ids = _targeted_task_ids(snapshot, expected_operation)
    return (
        task_target_ids is None
        or frozenset(task_target_ids) == requested_target_ids
    )


def _targeted_task_confirmed(
    snapshot: DreameLawnMowerSnapshot,
    baseline: DreameLawnMowerSnapshot | None,
    expected_statuses: frozenset[str],
    *,
    expected_operation: int,
    requested_target_ids: frozenset[int] | None = None,
) -> bool:
    """Require requested task evidence and a transition from pre-command state."""
    if baseline is None:
        return False
    if _targeted_task_matches_preflight(
        baseline,
        expected_operation,
        requested_target_ids=requested_target_ids,
    ):
        return False
    task_status = str(getattr(snapshot, "task_status", "") or "").lower()
    if task_status not in expected_statuses:
        return False
    if getattr(snapshot, "task_operation", None) != expected_operation:
        return False
    if requested_target_ids:
        task_target_ids = _targeted_task_ids(snapshot, expected_operation)
        if (
            task_target_ids is None
            or frozenset(task_target_ids) != requested_target_ids
        ):
            return False
    if not _targeted_task_is_active(snapshot):
        return False
    return _task_confirmation_key(snapshot) != _task_confirmation_key(baseline)


class DreameLawnMowerClient(
    _DreameLawnMowerCameraMixin,
    _DreameLawnMowerClientCoreMixin,
    _DreameLawnMowerClientDeviceSettingsMixin,
    _DreameLawnMowerClientSchedulesMixin,
    _DreameLawnMowerClientSettingsMixin,
    _DreameLawnMowerClientMapsMixin,
    _DreameLawnMowerClientTrackingMixin,
):
    """Small async wrapper around the reverse-engineered mower protocol."""

    def __init__(
        self,
        *,
        username: str,
        password: str,
        country: str,
        account_type: str,
        descriptor: DreameLawnMowerDescriptor,
        session: _ClientSession | None = None,
    ) -> None:
        if account_type not in SUPPORTED_ACCOUNT_TYPES:
            raise ValueError(f"Unsupported account type: {account_type}")

        self._username = username
        self._password = password
        self._country = country
        self._account_type = account_type
        self._descriptor = descriptor
        self._http_session = session
        self._owns_http_session = session is None
        self._async_cloud: _DreameCloudSession | None = None
        self._cloud_read_tasks: set[asyncio.Task[Any]] = set()
        self._native_updates: _NativeDeviceUpdates | None = None
        self._drive_preview: asyncio.Task[dict[str, Any]] | None = None
        self.last_drive_check: dict[str, Any] | None = None
        self._native_mqtt_connection: _NativeMqttConnection | None = None
        self._device: Any | None = None
        self._device_ownership_lock = _threading.Lock()
        self._refresh_lock = asyncio.Lock()
        self._schedule_operation_lock = _threading.RLock()
        self._schedule_async_gate = asyncio.Lock()
        self._device_settings_write_lock = asyncio.Lock()
        self._task_control_gate = asyncio.Lock()
        self._task_control_admission_gate = asyncio.Lock()
        self._app_schedule_retry_offset = 0
        self._schedule_protocols: dict[int, str] = {}
        self._schedule_document_versions: dict[int, int] = {}
        self._schedule_document_retry_versions: dict[int, int] = {}
        self._closing = False
        self._update_callback: _typing.Callable[[], None] | None = None
        self._latest_snapshot: DreameLawnMowerSnapshot | None = None
        self._latest_runtime_status_blob: DreameLawnMowerStatusBlob | None = None
        self._position_tracker = _MowerPositionTracker()
        self._runtime_geometry_lock = _threading.RLock()
        # Charging station reported by finished task summaries, in map units.
        self._charger_history: ZoneMowingHistory | None = None
        # Current revision -> summarized ancestor proven by unchanged geometry.
        self._map_lineage: dict[str, str] = {}
        self._runtime_geometry_revision = 0
        self._runtime_geometry_map_index: int | None = None
        self._observed_map_geometry: tuple[int, str] | None = None
        self._runtime_live_track_segments: tuple[
            tuple[tuple[int, int], ...],
            ...,
        ] = ()
        self._last_runtime_track_blob_hex: str | None = None
        self._runtime_live_geometry_identity: str | None = None
        self._runtime_map_identity_expires_at: datetime | None = datetime.max.replace(
            tzinfo=UTC
        )
        self._runtime_live_map_index: int | None = None
        self._runtime_live_task_id: int | None = None
        self._runtime_session_active: bool | None = None
        self._latest_cloud_device_info: Mapping[str, Any] | None = None
        self._cloud_device_info_refreshed_at = 0.0
        self._cloud_device_info_error: DreameLawnMowerError | None = None
        self._last_camera_stream_diagnostics: Mapping[str, Any] = {}
        self._app_map_object_cache_lock = _threading.Lock()
        self._app_map_download_lock = _threading.Lock()
        self._app_map_payload_cache: dict[int, dict[str, Any]] = {}
        self._point_cloud_generation_lock = _threading.Lock()
        self._latest_app_map_inventory_identity: str | None = None
        self._latest_app_map_object_inventory_identity: str | None = None
        self._latest_app_map_object_names: tuple[str | None, ...] = ()

    @property
    def descriptor(self) -> DreameLawnMowerDescriptor:
        """Return the selected mower descriptor."""
        return self._descriptor

    @property
    def device(self) -> Any | None:
        """Return the currently connected upstream device instance."""
        return self._device

    def set_update_callback(
        self,
        callback: _typing.Callable[[], None] | None,
    ) -> None:
        """Register a callback for cached device updates from MQTT or polling."""
        self._update_callback = callback
        if self._device is not None:
            self._device.listen(callback)

    @classmethod
    async def async_discover_devices(
        cls,
        *,
        username: str,
        password: str,
        country: str,
        account_type: str,
        session: _ClientSession | None = None,
    ) -> Sequence[DreameLawnMowerDescriptor]:
        """Discover mowers using a borrowed session, or a temporary owned session."""
        options = {
            "username": username, "password": password,
            "country": country, "account_type": account_type,
        }
        if session is not None:
            return await _async_discover_devices(session, **options)
        async with _ClientSession(trust_env=True) as owned_session:
            return await _async_discover_devices(owned_session, **options)

    async def async_refresh_authoritative_snapshot(
        self,
        *,
        deadline: float | None = None,
    ) -> DreameLawnMowerSnapshot:
        """Force a device-property read for a safety-critical decision."""
        return await self._async_refresh_authoritative_snapshot(deadline=deadline)

    async def async_refresh_video_safety_snapshot(self) -> DreameLawnMowerSnapshot:
        """Read fresh physical state for the live-video startup gate."""
        return await self._async_refresh_authoritative_snapshot(for_video=True)

    async def _async_get_cached_start_mowing_session_identity(self) -> bool | None:
        """Read the device's current start branch under its MQTT state lock."""
        from .client_core import _device_start_session_identity
        from .client_state_reads import async_read_device_state

        return await async_read_device_state(
            self, _device_start_session_identity, refresh=False,
        )

    async def _async_cached_authoritative_snapshot(self) -> DreameLawnMowerSnapshot:
        """Apply heartbeat reconciliation to the current in-memory device state."""
        from .client_state_reads import async_read_device_state

        return await async_read_device_state(
            self, self._snapshot_from_device, refresh=False,
        )

    async def _async_update_device(
        self, *, force_request_properties: bool = False,
        deadline: float | None = None,
        video_read: LidaxVideoStateRead | None = None,
        remote_read: LidaxRemoteControlRead | None = None,
    ) -> DreameMowerDevice:
        """Use native polling while retaining owned synchronous startup."""
        from .client_refresh import async_update_device

        return await async_update_device(
            self, force_request_properties=force_request_properties, deadline=deadline,
            video_read=video_read,
            remote_read=remote_read,
        )

    async def async_refresh(self) -> DreameLawnMowerSnapshot:
        """Refresh device state and return a normalized snapshot."""
        from .client_presence import MowerOfflineError, async_cached_offline_snapshot

        offline = await async_cached_offline_snapshot(self)
        if offline is not None:
            return offline
        try:
            device = await self._async_update_device()
        except MowerOfflineError:
            # Startup has authenticated the account and published only cloud
            # presence. It has not initialized live properties or controls.
            assert self._latest_snapshot is not None
            return self._latest_snapshot
        info_raw = getattr(getattr(device, "info", None), "raw", {}) or {}
        device_info = info_raw.get("deviceInfo", {}) or {}
        refreshed_model = (
            getattr(getattr(device, "info", None), "model", None)
            or self._descriptor.model
        )
        self._descriptor = self._descriptor.__class__(
            did=self._descriptor.did,
            name=getattr(device, "name", None) or self._descriptor.name,
            model=refreshed_model,
            display_model=display_name_for_model(
                refreshed_model,
                fallback_name=device_info.get("displayName"),
            )
            or self._descriptor.display_model,
            account_type=self._descriptor.account_type,
            country=self._descriptor.country,
            host=getattr(device, "host", None) or self._descriptor.host,
            mac=getattr(device, "mac", None) or self._descriptor.mac,
            token=getattr(device, "token", None) or self._descriptor.token,
            raw=self._descriptor.raw,
        )
        from .client_state_reads import (
            async_poll_docked_task_state,
            async_read_device_state,
        )
        from .runtime_state import (
            DOCKED_TASK_POLL_MODEL,
            DOCKED_TASK_POLL_STATES,
            needs_docked_task_evidence,
        )

        def snapshot_current(
            current: Any, *,
            fallback_status_blob: DreameLawnMowerStatusBlob | None = None,
        ) -> DreameLawnMowerSnapshot:
            if current is not device:
                raise DreameLawnMowerConnectionError(
                    "Device changed during snapshot refresh"
                )
            return self._display_snapshot_from_device(
                current, fallback_status_blob=fallback_status_blob,
            )

        snapshot = await async_read_device_state(
            self, snapshot_current, refresh=False,
        )
        docked_lidax = (
            self._descriptor.model == DOCKED_TASK_POLL_MODEL
            and snapshot.activity == "docked"
            and snapshot.state in DOCKED_TASK_POLL_STATES
        )
        try:
            status_blob = await self.async_get_status_blob()
        except DreameLawnMowerConnectionError:
            status_blob = None
        if docked_lidax:
            # A newer MQTT update can arrive during the status read. Rebuild
            # from current device state and use the cloud frame only as fallback.
            cloud_status = (
                status_blob if status_blob is not None and status_blob.source == "cloud"
                else None
            )
            snapshot = await async_read_device_state(
                self,
                lambda current: snapshot_current(
                    current, fallback_status_blob=cloud_status,
                ),
                refresh=False,
            )
            if needs_docked_task_evidence(snapshot):
                snapshot = await async_poll_docked_task_state(self, device, snapshot)
        elif status_blob is not None:
            snapshot = snapshot_with_heartbeat_task_state(
                snapshot,
                status_blob,
                observed_at=time.time(),
                active_state_observed_at=getattr(
                    self,
                    "_raw_runtime_state_observed_at",
                    None,
                ),
            )

        try:
            cloud_device_info = await self._async_get_cached_cloud_device_info()
        except DreameLawnMowerConnectionError:
            cloud_device_info = self._latest_cloud_device_info
        if isinstance(cloud_device_info, Mapping):
            snapshot = snapshot_with_cloud_presence(snapshot, cloud_device_info)
        with self._runtime_geometry_lock:
            self._latest_snapshot = snapshot
        return snapshot

    @_serialized_task_control
    async def async_start_mowing(self) -> bool | None:
        """Start mowing and report fresh, resumed, or unknown session identity."""
        try:
            status_blob = await self.async_get_status_blob(
                refresh=True,
                include_cloud=True,
            )
        except DreameLawnMowerConnectionError:
            status_blob = None
        if status_blob is not None and status_blob.task_resumable:
            async def resume(_cloud: _DreameCloudSession) -> bool:
                try:
                    await self._async_call_mowing_task(
                            RESUME_MOWING_REQUEST, task_name="resume mowing",
                        )
                except _DreameLawnMowerCommandRejectedError:
                    raise
                except DreameLawnMowerConnectionError as err:
                    await self._async_reconcile_ambiguous_mutation(
                        "resume mowing",
                        err,
                        lambda snapshot: bool(
                            snapshot_session_control_state(snapshot) == "mowing"
                            and not getattr(snapshot, "task_resumable", False)
                        ),
                    )
                return False

            return await self._async_cloud_read(resume)
        if (
            status_blob is not None
            and status_blob.mowing_session_active is True
            and status_blob.task_status in {"starting", "mowing"}
            and await self._async_get_cached_start_mowing_session_identity() is False
        ):
            return False
        return await self._async_call_start_mowing_with_session_identity()

    async def _async_call_start_mowing_with_session_identity(
        self, *, require_new_session: bool = False,
        admission: _typing.Callable[[], bool] | None = None,
    ) -> bool | None:
        """Start through the shared device policy and retain session identity."""
        from .client_start_control import async_start_with_session_identity

        return await async_start_with_session_identity(
            self, require_new_session=require_new_session, admission=admission,
        )

    @_serialized_task_control
    async def async_pause(self) -> None:
        """Pause mowing."""
        await self._async_pause_mowing()

    async def _async_pause_mowing(
        self, *, admission: _typing.Callable[[], bool] | None = None,
    ) -> None:
        """Execute pause under the caller's serialized task-control ownership."""
        from .client_device_actions import async_run_device_plan

        async def pause(_cloud: _DreameCloudSession) -> None:
            try:
                await async_run_device_plan(
                    self, lambda device: device._pause_plan(), admission=admission,
                )
            except _DeviceCommandRejectedException as error:
                raise _DreameLawnMowerCommandRejectedError(str(error)) from error
            except DeviceException as error:
                await self._async_reconcile_ambiguous_mutation(
                    "pause mowing", DreameLawnMowerConnectionError(str(error)),
                    lambda snapshot: bool(
                        snapshot.paused or snapshot.task_status == "paused"
                    ),
                )

        await self._async_cloud_read(pause)

    @_serialized_task_control
    async def async_control_managed_task(
        self, command: str, *, expected_task_id: int, expected_map_index: int,
        admission: _typing.Callable[[], bool],
    ) -> str:
        """Restrict an automation control to its confirmed task and active map."""
        from .client_managed_control import async_control_owned_task

        return await async_control_owned_task(
            self, command, expected_task_id=expected_task_id,
            expected_map_index=expected_map_index, admission=admission,
        )

    @_serialized_task_control
    async def async_start_fresh_mowing(
        self, *, expected_map_index: int | None = None,
        admission: _typing.Callable[[], bool] | None = None,
    ) -> bool | None:
        """Start an explicit all-area task, refusing resumable or unknown sessions."""
        baseline = await self.async_refresh_authoritative_snapshot()
        if (
            baseline.task_resumable is not False
            or baseline.mowing_session_active is not False
            or baseline.docked is not True
            or not _scheduled_fault_clear(baseline)
        ):
            raise _DreameLawnMowerCommandRejectedError(
                "A fresh scheduled run requires a docked mower with no existing task."
            )
        admission = _scheduled_admission(self, baseline, admission)
        if expected_map_index is not None:
            await self._async_require_active_task_map(
                expected_map_index, "scheduled mowing",
            )
        if admission is not None and not admission():
            raise _MowingAdmissionRevokedError(
                "Scheduled mowing permission was revoked"
            )
        return await self._async_call_start_mowing_with_session_identity(
            require_new_session=True,
            admission=admission,
        )

    async def async_get_schedule_start_evidence(self) -> dict[str, Any]:
        """Read native plans against a fresh authoritative map inventory."""
        from .client_schedule_async import async_read_start_evidence

        return await async_read_start_evidence(self)

    @_serialized_task_control
    async def async_cancel_current_task(self) -> bool:
        """End the current task and require authoritative inactive readback.

        Returns ``False`` when the mower was already outside an active task and
        ``True`` after a dispatched stop is confirmed. The stop command is never
        retried after dispatch, even when its response is lost.
        """
        async def cancel(_cloud: _DreameCloudSession) -> bool:
            return await self._async_cancel_current_task()

        return await self._async_cloud_read(cancel)

    async def _async_stop_current_task(self) -> None:
        """Dispatch guarded native STOP; the caller owns task settlement."""
        from .client_device_actions import async_run_device_plan

        try:
            await async_run_device_plan(
                self, lambda device: device._stop_plan(authoritative_task_active=True),
            )
        except _DeviceCommandRejectedException as error:
            raise _DreameLawnMowerCommandRejectedError(str(error)) from error
        except DeviceException as error:
            raise DreameLawnMowerConnectionError(str(error)) from error

    async def _async_cancel_current_task(self) -> bool:
        """Keep authoritative preflight, dispatch and settlement in one lifetime."""
        baseline = await self.async_refresh_authoritative_snapshot()
        if _snapshot_is_fast_mapping(baseline):
            raise _DreameLawnMowerCommandRejectedError(
                "The mower is creating a map. Cancel current task cannot be used "
                "because this device interprets Stop as Return to Dock during "
                "fast mapping. Finish or stop mapping in the mower app."
            )
        if not _snapshot_requires_task_cancel(baseline):
            return False

        ambiguous_stop_error: DreameLawnMowerConnectionError | None = None
        try:
            await self._async_stop_current_task()
        except (
            _DreameLawnMowerCommandRejectedError,
            InvalidActionException,
        ) as stop_error:
            deadline = _task_cancel_confirmation_deadline()
            # The task can finish naturally between the preflight read and STOP.
            # Accept that race only after a fresh authoritative inactive readback.
            try:
                snapshot = await self.async_refresh_authoritative_snapshot(
                    deadline=deadline
                )
            except DreameLawnMowerConnectionError as read_error:
                if isinstance(stop_error, InvalidActionException):
                    raise _DreameLawnMowerCommandRejectedError(
                        str(stop_error)
                    ) from read_error
                raise stop_error from read_error
            if not _snapshot_requires_task_cancel(snapshot):
                return True
            if isinstance(stop_error, InvalidActionException):
                raise _DreameLawnMowerCommandRejectedError(
                    str(stop_error)
                ) from stop_error
            raise
        except DreameLawnMowerConnectionError as stop_error:
            # STOP may have reached the mower before its reply was lost. Do
            # not redispatch it; use the complete dedicated settlement window.
            ambiguous_stop_error = stop_error

        # Transport dispatch has its own protocol timeout. Give the mower the
        # complete confirmation window after that dispatch returns or raises.
        deadline = _task_cancel_confirmation_deadline()
        readable = False
        latest_readback_failed = False
        delay = _TASK_CANCEL_CONFIRMATION_INITIAL_DELAY_SECONDS
        reads = 0
        while (
            reads < _TASK_CANCEL_CONFIRMATION_MAX_READS
            and (remaining := deadline - time.monotonic()) > 0
        ):
            await asyncio.sleep(min(delay, remaining))
            reads += 1
            try:
                snapshot = await self.async_refresh_authoritative_snapshot(
                    deadline=deadline
                )
            except DreameLawnMowerConnectionError:
                latest_readback_failed = True
                delay = _TASK_CANCEL_CONFIRMATION_POLL_INTERVAL_SECONDS
                continue
            readable = True
            latest_readback_failed = False
            if not _snapshot_requires_task_cancel(snapshot):
                return True
            delay = _TASK_CANCEL_CONFIRMATION_POLL_INTERVAL_SECONDS

        if readable and latest_readback_failed:
            readback_error = DreameLawnMowerConnectionError(
                "The mower may have received the cancel request, but final "
                "authoritative state readback became unavailable after it was "
                "last observed active. Refresh the mower state before trying again."
            )
            if ambiguous_stop_error is not None:
                raise readback_error from ambiguous_stop_error
            raise readback_error
        if readable:
            if ambiguous_stop_error is not None:
                raise DreameLawnMowerConnectionError(
                    "The mower may have received the cancel request, but it "
                    "still reports an active task. Refresh the mower state "
                    "before trying again."
                ) from ambiguous_stop_error
            raise _DreameLawnMowerCommandRejectedError(
                "The mower acknowledged the cancel request but still reports an "
                "active, paused, or returning task. Wait for the mower state to "
                "settle before trying again."
            )
        readback_error = DreameLawnMowerConnectionError(
            "The mower may have received the cancel request, but every "
            "authoritative state readback failed. Refresh the mower state before "
            "trying again."
        )
        if ambiguous_stop_error is not None:
            raise readback_error from ambiguous_stop_error
        raise readback_error

    @_serialized_task_control
    async def async_dock(self) -> None:
        """End an active mowing session and return the mower to base."""
        async def dock(_cloud: _DreameCloudSession) -> None:
            await self._async_stop_then_dock()

        await self._async_cloud_read(dock)

    async def _async_device_control(
        self, *, dock: bool,
        admission: _typing.Callable[[], bool] | None = None,
    ) -> None:
        """Run a native dock or ordinary STOP with existing confirmation policy."""
        from .client_device_actions import async_run_device_plan

        plan_options: dict[str, Any] = (
            {"admission": admission} if admission is not None else {}
        )

        async def control(_cloud: _DreameCloudSession) -> None:
            try:
                await async_run_device_plan(
                    self, lambda device: (
                        device._dock_plan() if dock else device._ordinary_stop_plan()
                    ),
                    **plan_options,
                )
            except _DeviceCommandRejectedException as error:
                raise _DreameLawnMowerCommandRejectedError(str(error)) from error
            except DeviceException as error:
                await self._async_reconcile_ambiguous_mutation(
                    "return to dock" if dock else "stop mowing",
                    DreameLawnMowerConnectionError(str(error)),
                    lambda snapshot: bool(
                        snapshot.returning or snapshot.docked or snapshot.state
                        in {"returning", "charging", "charging_completed"}
                    ) if dock else bool(
                        snapshot.mowing_session_active is False or (
                            not snapshot.started and not snapshot.mowing
                            and not snapshot.paused
                        )
                    ),
                )

        await self._async_cloud_read(control)

    async def _async_stop_then_dock(
        self, *, admission: _typing.Callable[[], bool] | None = None,
    ) -> None:
        """Keep the complete dock sequence under the caller's operation lifetime."""
        try:
            snapshot = await self.async_refresh()
        except DreameLawnMowerConnectionError:
            await self._async_device_control(
                dock=True,
                **({"admission": admission} if admission is not None else {}),
            )
            return
        initial_state = snapshot_session_control_state(snapshot)

        async def async_refresh_state() -> str | None:
            return snapshot_session_control_state(await self.async_refresh())

        await async_stop_then_dock(
            initial_state=initial_state,
            stop=lambda: self._async_device_control(
                dock=False,
                **({"admission": admission} if admission is not None else {}),
            ),
            dock=lambda: self._async_device_control(
                dock=True,
                **({"admission": admission} if admission is not None else {}),
            ),
            refresh_state=async_refresh_state,
        )

    async def async_find_mower(self) -> Any:
        """Play the mower's locator sound without changing its task."""
        from .mowing_tasks import build_find_mower_request

        return await self._async_call_mowing_task(
            build_find_mower_request(), task_name="find mower",
        )

    @_serialized_task_control
    async def async_dock_without_stopping(self) -> None:
        """Return to base while preserving a resumable mowing session."""
        await self._async_device_control(dock=True)

    @_map_scoped_task_control
    async def async_start_zone_mowing(
        self, zone_ids: Sequence[int], *, require_inactive_task: bool = False,
        expected_map_index: int | None = None,
        admission: _typing.Callable[[], bool] | None = None,
    ) -> Any:
        """Start mower-native zone mowing for explicit map area ids."""
        normalized_zone_ids = [int(zone_id) for zone_id in zone_ids]
        baseline = await self._async_refresh_authoritative_snapshot()
        requested_zone_ids = frozenset(normalized_zone_ids)
        self._require_targeted_task_preflight(
            "zone mowing",
            baseline,
            _MOWING_TASK_ZONE,
            requested_target_ids=requested_zone_ids,
            require_inactive_task=require_inactive_task,
        )
        if require_inactive_task:
            admission = _scheduled_admission(self, baseline, admission)
        await self._async_require_active_task_map(expected_map_index, "zone mowing")
        if admission is not None and not admission():
            raise _MowingAdmissionRevokedError(
                "Scheduled mowing permission was revoked"
            )
        async def start_task(_cloud: _DreameCloudSession) -> Any:
            try:
                response = await self._async_call_mowing_task(
                    build_zone_mowing_request(normalized_zone_ids),
                    task_name="zone mowing",
                    **({"admission": admission} if admission is not None else {}),
                )
            except _DreameLawnMowerCommandRejectedError:
                raise
            except DreameLawnMowerConnectionError as err:
                await self._async_require_targeted_task_confirmation(
                    "zone mowing",
                    baseline,
                    _ZONE_TASK_CONFIRMATION_STATUSES,
                    expected_operation=_MOWING_TASK_ZONE,
                    requested_target_ids=requested_zone_ids,
                    original_error=err,
                )
                return None
            await self._async_require_targeted_task_confirmation(
                "zone mowing",
                baseline,
                _ZONE_TASK_CONFIRMATION_STATUSES,
                expected_operation=_MOWING_TASK_ZONE,
                requested_target_ids=requested_zone_ids,
            )
            return response

        return await self._async_cloud_read(start_task)

    @_map_scoped_task_control
    async def async_start_edge_mowing(
        self,
        contour_ids: Sequence[Sequence[int]],
        *,
        require_inactive_task: bool = False,
        expected_map_index: int | None = None,
        admission: _typing.Callable[[], bool] | None = None,
    ) -> Any:
        """Start edge mowing for one or more contour id pairs."""
        normalized_contour_ids = [
            [int(value) for value in contour_id[:2]]
            for contour_id in contour_ids
        ]
        baseline = await self._async_refresh_authoritative_snapshot()
        self._require_targeted_task_preflight(
            "edge mowing",
            baseline,
            _MOWING_TASK_EDGE,
            require_inactive_task=require_inactive_task,
        )
        if require_inactive_task:
            admission = _scheduled_admission(self, baseline, admission)
        await self._async_require_active_task_map(expected_map_index, "edge mowing")
        if admission is not None and not admission():
            raise _MowingAdmissionRevokedError(
                "Scheduled mowing permission was revoked"
            )
        async def start_task(_cloud: _DreameCloudSession) -> Any:
            try:
                response = await self._async_call_mowing_task(
                    build_edge_mowing_request(normalized_contour_ids),
                    task_name="edge mowing",
                    **({"admission": admission} if admission is not None else {}),
                )
            except _DreameLawnMowerCommandRejectedError:
                raise
            except DreameLawnMowerConnectionError as err:
                await self._async_require_targeted_task_confirmation(
                    "edge mowing",
                    baseline,
                    _EDGE_TASK_CONFIRMATION_STATUSES,
                    expected_operation=_MOWING_TASK_EDGE,
                    original_error=err,
                )
                return None
            await self._async_require_targeted_task_confirmation(
                "edge mowing",
                baseline,
                _EDGE_TASK_CONFIRMATION_STATUSES,
                expected_operation=_MOWING_TASK_EDGE,
            )
            return response

        return await self._async_cloud_read(start_task)

    @_map_scoped_task_control
    async def async_start_spot_mowing(
        self, spot_ids: Sequence[int], *, require_inactive_task: bool = False,
        expected_map_index: int | None = None,
        admission: _typing.Callable[[], bool] | None = None,
    ) -> Any:
        """Start mower-native spot mowing for explicit saved spot area ids."""
        normalized_spot_ids = [int(spot_id) for spot_id in spot_ids]
        requested_spot_ids = frozenset(normalized_spot_ids)
        baseline = await self._async_refresh_authoritative_snapshot()
        self._require_targeted_task_preflight(
            "spot mowing",
            baseline,
            _MOWING_TASK_SPOT,
            requested_target_ids=requested_spot_ids,
            require_inactive_task=require_inactive_task,
        )
        if require_inactive_task:
            admission = _scheduled_admission(self, baseline, admission)
        await self._async_require_active_task_map(expected_map_index, "spot mowing")
        if admission is not None and not admission():
            raise _MowingAdmissionRevokedError(
                "Scheduled mowing permission was revoked"
            )
        async def start_task(_cloud: _DreameCloudSession) -> Any:
            try:
                response = await self._async_call_mowing_task(
                    build_spot_mowing_request(normalized_spot_ids),
                    task_name="spot mowing",
                    **({"admission": admission} if admission is not None else {}),
                )
            except _DreameLawnMowerCommandRejectedError:
                raise
            except DreameLawnMowerConnectionError as err:
                await self._async_require_targeted_task_confirmation(
                    "spot mowing",
                    baseline,
                    _SPOT_TASK_CONFIRMATION_STATUSES,
                    expected_operation=_MOWING_TASK_SPOT,
                    requested_target_ids=requested_spot_ids,
                    original_error=err,
                )
                return None
            await self._async_require_targeted_task_confirmation(
                "spot mowing",
                baseline,
                _SPOT_TASK_CONFIRMATION_STATUSES,
                expected_operation=_MOWING_TASK_SPOT,
                requested_target_ids=requested_spot_ids,
            )
            return response

        return await self._async_cloud_read(start_task)

    @staticmethod
    def _require_targeted_task_preflight(
        label: str,
        baseline: DreameLawnMowerSnapshot,
        expected_operation: int,
        *,
        requested_target_ids: frozenset[int] | None = None,
        require_inactive_task: bool = False,
    ) -> None:
        """Reject repeat targeted commands that lack new-task evidence."""
        if require_inactive_task and (
            baseline.docked is not True
            or not _scheduled_fault_clear(baseline)
            or baseline.mowing_session_active is not False
            or baseline.task_resumable is not False
        ):
            raise _DreameLawnMowerCommandRejectedError(
                "Scheduled mowing requires a docked mower with no active or "
                "resumable task at dispatch."
            )
        if (
            _targeted_task_is_active(baseline)
            and getattr(baseline, "task_operation", None) is None
        ):
            raise _DreameLawnMowerCommandRejectedError(
                "The mower has an active task whose exact mode is not yet "
                "reported. Wait for it to finish or stop it before starting "
                "another targeted task."
            )
        if _targeted_task_matches_preflight(
            baseline,
            expected_operation,
            requested_target_ids=requested_target_ids,
        ):
            raise _DreameLawnMowerCommandRejectedError(
                f"The mower is already executing a {label} task, so a new "
                "targeted request cannot be verified. Wait for it to finish or "
                "stop it before starting another task of this type."
            )

    async def _async_require_targeted_task_confirmation(
        self,
        label: str,
        baseline: DreameLawnMowerSnapshot,
        expected_statuses: frozenset[str],
        *,
        expected_operation: int,
        requested_target_ids: frozenset[int] | None = None,
        original_error: DreameLawnMowerConnectionError | None = None,
    ) -> None:
        """Require bounded task-type evidence after a targeted write attempt."""
        readable = False
        last_fresh_snapshot: DreameLawnMowerSnapshot | None = None
        conflicting_task_seen = False
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        deadline = time.monotonic() + _TARGETED_TASK_CONFIRMATION_TIMEOUT_SECONDS
        for offset in _TARGETED_TASK_CONFIRMATION_OFFSETS_SECONDS:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            delay = started_at + offset - loop.time()
            if delay > 0:
                await asyncio.sleep(min(delay, remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                snapshot = await self._async_refresh_authoritative_snapshot(
                    deadline=deadline,
                )
            except DreameLawnMowerConnectionError:
                last_fresh_snapshot = None
                try:
                    snapshot = await self._async_cached_authoritative_snapshot()
                except DreameLawnMowerConnectionError:
                    continue
                readable = readable or (
                    _task_confirmation_key(snapshot)
                    != _task_confirmation_key(baseline)
                )
            else:
                readable = True
                last_fresh_snapshot = snapshot
            conflicting_task_seen = (
                conflicting_task_seen
                or _task_confirmation.targeted_task_conflicts(
                    snapshot, expected_operation, requested_target_ids
                )
            )
            if _targeted_task_confirmed(
                snapshot,
                baseline,
                expected_statuses,
                expected_operation=expected_operation,
                requested_target_ids=requested_target_ids,
            ):
                return

        transit_refresh_failed = False
        if original_error is None:
            transit_deadline = started_at + _TARGETED_TASK_TRANSIT_TIMEOUT_SECONDS
            while (
                last_fresh_snapshot is not None
                and not conflicting_task_seen
                and _task_confirmation.acknowledged_task_in_transit(
                    last_fresh_snapshot, baseline, expected_operation,
                    requested_target_ids,
                )
            ):
                if self._task_control_admission_gate.locked():
                    if transit_refresh_failed:
                        break
                    # A newer control (pause, dock, stop) is waiting. The start
                    # was acknowledged and is under way; yield to it.
                    _LOGGER.warning(
                        "The mower acknowledged %s and is driving to its task; "
                        "a newer control takes over before the task is published.",
                        label,
                    )
                    return
                remaining = transit_deadline - loop.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(
                    min(_TARGETED_TASK_TRANSIT_POLL_SECONDS, remaining)
                )
                read_budget = min(
                    _TARGETED_TASK_TRANSIT_READ_TIMEOUT_SECONDS,
                    transit_deadline - loop.time(),
                )
                if read_budget <= 0:
                    break
                try:
                    async with asyncio.timeout(read_budget):
                        snapshot = await self._async_refresh_authoritative_snapshot(
                            deadline=time.monotonic() + read_budget,
                        )
                except (DreameLawnMowerConnectionError, TimeoutError):
                    transit_refresh_failed = True
                    continue
                transit_refresh_failed = False
                last_fresh_snapshot = snapshot
                conflicting_task_seen = (
                    _task_confirmation.targeted_task_conflicts(
                        snapshot, expected_operation, requested_target_ids
                    )
                )
                if _targeted_task_confirmed(
                    snapshot,
                    baseline,
                    expected_statuses,
                    expected_operation=expected_operation,
                    requested_target_ids=requested_target_ids,
                ):
                    return

        if original_error is not None:
            raise DreameLawnMowerConnectionError(
                f"The mower may have received the {label} request, but its exact "
                "targeted task could not be confirmed after the connection was "
                "interrupted. Refresh the mower state before trying again."
            ) from original_error
        if transit_refresh_failed:
            raise DreameLawnMowerConnectionError(
                f"The mower acknowledged the {label} request, but fresh task "
                "readback failed during station departure. Check the mower "
                "state before retrying."
            )
        if (
            last_fresh_snapshot is not None
            and not conflicting_task_seen
            and _task_confirmation.acknowledged_task_started_without_metadata(
                last_fresh_snapshot, baseline
            )
        ):
            _LOGGER.warning(
                "The mower acknowledged %s and a fresh heartbeat confirms a new "
                "mowing session; exact task targets remain unverified because "
                "the mower has not yet published native task metadata.",
                label,
            )
            return
        if readable:
            raise _DreameLawnMowerCommandRejectedError(
                f"The mower acknowledged the {label} request but did not enter "
                "the requested task. It may have started another mowing mode; "
                "check the mower state and stop any incorrect task before retrying."
            )
        raise DreameLawnMowerConnectionError(
            f"The mower acknowledged the {label} request, but its task type could "
            "not be confirmed because every state readback failed. Check the mower "
            "state before retrying."
        )

    async def _async_call_mowing_task(
        self, action: Mapping[str, Any], *, task_name: str,
        admission: _typing.Callable[[], bool] | None = None,
    ) -> Any:
        """Dispatch one app task through the native command and reply owners."""
        from .client_app_reads import async_command_app_action
        from .mowing_tasks import client_task_result

        def guard_dispatch() -> None:
            if admission is not None and not admission():
                raise _MowingAdmissionRevokedError(
                    "Mowing permission revoked before dispatch"
                )

        try:
            response = await async_command_app_action(
                self, action, deadline=time.monotonic() + 20,
                on_send=guard_dispatch if admission else None,
            )
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err
        return client_task_result(response, task_name=task_name)

    async def _async_require_active_task_map(
        self, expected_map_index: int | None, task_name: str,
    ) -> None:
        """Check a queued target's map after state preparation and before dispatch."""
        current_map_index = await self.async_get_current_app_map_index()
        _require_task_map_index(
            expected_map_index, current_map_index, task_name=task_name,
        )

    @_map_scoped_task_control
    async def async_go_to_maintenance_point(
        self, point_id: int, *, expected_map_index: int | None = None,
    ) -> Any:
        """Drive to one configured map maintenance point."""
        snapshot = await self.async_refresh_authoritative_snapshot()
        block_reason = _stationary_movement_block_reason(snapshot)
        if block_reason is not None:
            raise _DreameLawnMowerCommandRejectedError(block_reason)
        await self._async_require_active_task_map(
            expected_map_index, "maintenance point",
        )
        from .mowing_tasks import build_maintenance_point_request

        return await self._async_call_mowing_task(
            build_maintenance_point_request([int(point_id)]),
            task_name="maintenance point",
        )

    @_serialized_task_control
    async def async_start_point_patrol(
        self,
        point_ids: Sequence[int] | None = None,
        *,
        expected_map_index: int,
    ) -> Any:
        """Visit configured patrol points without mowing.

        When ``point_ids`` is omitted, every patrol point decoded from the active
        verified app map is visited. Explicit IDs must belong to that map too.
        Callers must supply ``expected_map_index`` to bind their selection
        across queued controls, including when visiting every point.
        """
        from .app_map_metadata import current_app_map_patrol_point_ids
        from .mowing_tasks import build_point_patrol_request

        request = (
            build_point_patrol_request(point_ids) if point_ids is not None else None
        )
        app_maps = await self.async_get_app_maps(include_objects=False)
        _require_task_map_index(
            expected_map_index, app_maps.get("current_map_index"),
            task_name="point patrol",
        )
        available_ids = current_app_map_patrol_point_ids(app_maps)
        if not available_ids:
            raise _DreameLawnMowerCommandRejectedError(
                "No patrol point is available on the verified active mower map."
            )
        if request is None:
            request = build_point_patrol_request(available_ids)
        if any(point_id not in available_ids for point_id in request["d"]["point"]):
            raise _DreameLawnMowerCommandRejectedError(
                "Every patrol point must belong to the verified active mower map."
            )
        snapshot = await self.async_refresh_authoritative_snapshot()
        block_reason = _stationary_movement_block_reason(snapshot)
        if block_reason is not None:
            raise _DreameLawnMowerCommandRejectedError(block_reason)
        current_map_index = await self.async_get_current_app_map_index()
        _require_task_map_index(
            app_maps.get("current_map_index"), current_map_index,
            task_name="point patrol",
        )
        return await self._async_call_mowing_task(request, task_name="point patrol")

    @_serialized_task_control
    async def async_start_edge_patrol(
        self,
        contour_ids: Sequence[Sequence[int]],
        *,
        expected_map_index: int,
    ) -> Any:
        """Patrol saved contours on the caller's required validated map."""
        snapshot = await self.async_refresh_authoritative_snapshot()
        block_reason = _stationary_movement_block_reason(snapshot)
        if block_reason is not None:
            raise _DreameLawnMowerCommandRejectedError(block_reason)
        current_map_index = await self.async_get_current_app_map_index()
        _require_task_map_index(
            expected_map_index, current_map_index, task_name="edge patrol",
        )
        from .mowing_tasks import build_edge_patrol_request

        return await self._async_call_mowing_task(
            build_edge_patrol_request(contour_ids),
            task_name="edge patrol",
        )

    @_serialized_task_control
    async def async_switch_current_map(self, map_index: int) -> Any:
        """Switch the active map only while idle and require map-list readback."""
        map_index = int(map_index)
        snapshot = await self.async_refresh_authoritative_snapshot()
        if (
            _snapshot_requires_task_cancel(snapshot)
            or _snapshot_blocks_idle_only_command(snapshot)
        ):
            raise _DreameLawnMowerCommandRejectedError(
                "The active map cannot be changed while any mower task is active, "
                "paused, repositioning, remotely controlled, or returning to the "
                "dock. Finish or "
                "cancel the task first."
            )

        async def switch(_cloud: _DreameCloudSession) -> Any:
            try:
                from .mowing_tasks import build_map_switch_request

                response = await self._async_call_mowing_task(
                    build_map_switch_request(map_index), task_name="map switch",
                )
            except _DreameLawnMowerCommandRejectedError:
                raise
            except DreameLawnMowerConnectionError:
                # A timed-out setter can still have reached the mower. The same
                # mandatory readback below decides whether it took effect.
                response = None

            readable = False
            for delay in (0.0, 0.75, 1.5, 3.0):
                if delay:
                    await asyncio.sleep(delay)
                try:
                    current_map_index = await self.async_get_current_app_map_index()
                except DreameLawnMowerConnectionError:
                    continue
                readable = True
                if current_map_index == map_index:
                    return response

            if readable:
                raise _DreameLawnMowerCommandRejectedError(
                    "The mower acknowledged the map switch but stayed on its previous "
                    "map. Map switching is only supported while no task is active."
                )
            raise DreameLawnMowerConnectionError(
                "The active map could not be confirmed because every map-list "
                "readback failed. Refresh the mower before trying again."
            )

        return await self._async_cloud_read(switch)

    async def async_get_vector_map_details(
        self, *, app_maps: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return JSON-safe parsed batch vector-map details."""
        from .client_vector_reads import async_vector_details

        return await async_vector_details(self, prefetched_app_maps=app_maps)

    async def async_get_remote_control_support(
        self,
        *,
        refresh: bool = False,
    ) -> DreameLawnMowerRemoteControlSupport:
        """Return whether the mower currently exposes remote-control support."""
        from .client_state_reads import async_read_device_state

        return await async_read_device_state(
            self, self._remote_control_support_from_device, refresh=refresh,
        )

    async def async_remote_control_preflight(self) -> dict[str, Any]:
        """Keep the check cancellable before it enters task or RPC admission."""
        if (self._drive_preview is not None or self._task_control_gate.locked()
                or self._task_control_admission_gate.locked()):
            raise DreameLawnMowerConnectionError("Drive check or control in progress.")
        preview = asyncio.create_task(self._run_drive_preview())
        self._drive_preview = preview
        try:
            return await preview
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if self._drive_preview is preview or (caller and caller.cancelling()):
                raise
            raise DreameLawnMowerConnectionError(
                "Drive check interrupted by a mower control."
            ) from None
        finally:
            if self._drive_preview is preview:
                self._drive_preview = None

    @_serialized_task_control
    async def _run_drive_preview(self) -> dict[str, Any]:
        """Run movement checks without constructing or sending a command."""
        from .client_remote_control import async_remote_control_step

        result: dict[str, Any] = await async_remote_control_step(
            self, 0, 0, False, check_only=True,
        )
        return result

    @_serialized_task_control
    async def async_remote_control_move_step(
        self,
        *,
        rotation: int = 0,
        velocity: int = 0,
        prompt: bool | None = None,
    ) -> Any:
        """Send one remote-control movement step.

        This can physically move the mower, so Home Assistant controls should be
        added only after the command shape is validated on real hardware.
        """
        _validate_remote_control_step(rotation=rotation, velocity=velocity)
        from .client_remote_control import async_remote_control_step

        return await async_remote_control_step(self, rotation, velocity, prompt)

    async def async_remote_control_stop(self) -> Any:
        """Send a remote-control stop step."""
        return await self.async_remote_control_move_step(
            rotation=0,
            velocity=0,
            prompt=False,
        )

    async def async_get_firmware_update_support(
        self,
        *,
        refresh: bool = False,
        include_cloud: bool = True,
        include_debug_ota_catalog: bool = False,
        language: str | None = "en",
    ) -> DreameLawnMowerFirmwareUpdateSupport:
        """Return firmware/update evidence without guessing availability."""
        from .client_firmware_reads import async_read_firmware_support

        return await async_read_firmware_support(
            self, refresh=refresh, include_cloud=include_cloud,
            include_debug_ota_catalog=include_debug_ota_catalog, language=language,
        )

    async def _async_get_decoded_status_blob(
        self, property_key: str, *, refresh: bool, include_cloud: bool,
    ) -> DreameLawnMowerStatusBlob | None:
        """Prefer device realtime data, then fetch missing status with native HTTP."""
        from .client_core import _decoded_realtime_status_blob
        from .client_state_reads import async_read_cached_property

        return await async_read_cached_property(
            self, property_key,
            lambda device: _decoded_realtime_status_blob(device, property_key),
            lambda response: self._decode_cloud_status_blob(response, property_key),
            refresh=refresh, include_cloud=include_cloud,
        )

    async def async_get_status_blob(
        self,
        *,
        refresh: bool = False,
        include_cloud: bool = True,
    ) -> DreameLawnMowerStatusBlob | None:
        """Return the latest decoded raw realtime status blob, if available."""
        return await self._async_get_decoded_status_blob(
            MOWER_RAW_STATUS_PROPERTY_KEY,
            refresh=refresh, include_cloud=include_cloud,
        )

    async def async_get_runtime_status_blob(
        self,
        *,
        refresh: bool = False,
        include_cloud: bool = True,
    ) -> DreameLawnMowerStatusBlob | None:
        """Return the latest decoded runtime-status blob, if available."""
        return await self._async_get_decoded_status_blob(
            MOWER_RUNTIME_STATUS_PROPERTY_KEY,
            refresh=refresh, include_cloud=include_cloud,
        )

    async def async_get_bluetooth_connected(
        self,
        *,
        refresh: bool = False,
        include_cloud: bool = True,
    ) -> bool | None:
        """Return whether the mower reports an active Bluetooth connection."""
        from .client_state_reads import async_read_cached_property

        return await async_read_cached_property(
            self, MOWER_BLUETOOTH_PROPERTY_KEY,
            self._bluetooth_connected_from_device, self._decode_cloud_bluetooth,
            refresh=refresh, include_cloud=include_cloud,
        )

    async def async_get_cached_snapshot(self) -> DreameLawnMowerSnapshot:
        """Return an owned snapshot from the latest in-memory device state."""
        from .client_state_reads import async_read_device_state

        return await async_read_device_state(
            self, self._display_snapshot_from_device, refresh=False,
        )

    async def async_capture_operation_snapshot(
        self,
        *,
        label: str | None = None,
        include_status_blob: bool = True,
        include_cloud_status_blob: bool = True,
        include_remote_control: bool = True,
        include_map_view: bool = False,
        include_firmware: bool = False,
        map_timeout: float = 6.0,
        map_interval: float = 0.5,
        language: str | None = "en",
    ) -> dict[str, Any]:
        """Capture a JSON-safe operational snapshot for supervised field tests.

        The snapshot is read-only. It refreshes mower state once, then optionally
        adds decoded realtime status, remote-control support, map-view
        diagnostics, and firmware/update evidence. It never starts mowing,
        remote control, camera streaming, or docking.
        """
        from .client_operation_reads import async_capture_operation_snapshot

        return await async_capture_operation_snapshot(
            self, label=label, include_status_blob=include_status_blob,
            include_cloud_status_blob=include_cloud_status_blob,
            include_remote_control=include_remote_control,
            include_map_view=include_map_view, include_firmware=include_firmware,
            map_timeout=map_timeout, map_interval=map_interval, language=language,
        )

    async def async_refresh_map_summary(
        self,
        *,
        timeout: float = 8.0,
        interval: float = 0.5,
    ) -> DreameLawnMowerMapSummary | None:
        """Try to refresh map data and return a normalized summary."""
        view = await self.async_refresh_map_view(timeout=timeout, interval=interval)
        return view.summary

    async def async_get_map_png(
        self,
        *,
        timeout: float = 8.0,
        interval: float = 0.5,
        label_scale: float = 1.0,
        style: MapRenderStyle | None = None,
    ) -> bytes | None:
        """Try to refresh the current mower map and return a rendered PNG."""
        view = await self.async_refresh_map_view(
            timeout=timeout,
            interval=interval,
            label_scale=label_scale,
            style=style,
        )
        return view.image_png

    async def _async_refresh_legacy_map_view(
        self,
        timeout: float,
        interval: float,
        *,
        label_scale: float = 1.0,
        style: MapRenderStyle | None = None,
    ) -> DreameLawnMowerMapView:
        from .client_map_views import async_legacy_map_view

        return await async_legacy_map_view(
            self, timeout=timeout, interval=interval,
            label_scale=label_scale, style=style,
        )

    async def async_refresh_map_view(
        self,
        *,
        timeout: float = 8.0,
        interval: float = 0.5,
        label_scale: float = 1.0,
        style: MapRenderStyle | None = None,
    ) -> DreameLawnMowerMapView:
        """Try to refresh map data and return metadata plus rendered image bytes."""
        from .client_map_views import async_map_view

        return await async_map_view(
            self, timeout=timeout, interval=interval,
            label_scale=label_scale, style=style,
        )

    async def async_get_mowing_map_scene(
        self, *, map_index: int, style: MapRenderStyle, label_scale: float = 1.0,
        app_maps: dict[str, Any] | None = None,
    ) -> MowingMapScene:
        """Read current geometry natively and render off the event loop."""
        from .client_vector_reads import async_mowing_scene

        return await async_mowing_scene(
            self, map_index=map_index, style=style, label_scale=label_scale,
            prefetched_app_maps=app_maps,
        )

    async def async_refresh_vector_map_view(
        self,
        *,
        label_scale: float = 1.0,
        current_map_index: int | None = None,
        style: MapRenderStyle | None = None,
        app_maps: dict[str, Any] | None = None,
    ) -> DreameLawnMowerMapView:
        """Refresh the batch/vector map path used for live mowing overlays."""
        from .client_vector_reads import async_vector_view

        return await async_vector_view(
            self, label_scale=label_scale,
            current_map_index=current_map_index,
            style=style, prefetched_app_maps=app_maps,
        )

    async def async_get_app_schedules(
        self,
        *,
        include_raw: bool = False,
        map_indices: Sequence[int] | None = None,
        chunk_size: int = SCHEDULE_CHUNK_SIZE,
        include_current_task: bool = True,
    ) -> dict[str, Any]:
        """Return read-only mower schedules from the app action protocol."""
        from .client_schedule_async import async_read_schedules

        return await async_read_schedules(
            self, include_raw=include_raw, map_indices=map_indices,
            chunk_size=chunk_size, include_current_task=include_current_task,
        )

    async def async_set_app_schedule_task_start_time(
        self,
        *,
        map_index: int,
        plan_id: int,
        week_day: int,
        task_index: int,
        start: int,
        execute: bool = False,
        confirm_write: bool = False,
    ) -> dict[str, Any]:
        """Preview or change one existing A2 daily all-area start time."""
        from .client_schedule_writes import async_run_schedule_write
        from .schedule_edit_plan import plan_schedule_start_time

        return await async_run_schedule_write(self, plan_schedule_start_time(
            self._descriptor.model, map_index, plan_id, week_day, task_index,
            start, execute, confirm_write,
        ))

    async def async_set_app_schedule_plan_enabled(
        self,
        *,
        map_index: int,
        plan_id: int,
        enabled: bool,
        execute: bool = False,
        confirm_write: bool = False,
    ) -> dict[str, Any]:
        """Build or execute the app action request to toggle a schedule plan."""
        from .client_schedule_writes import async_run_schedule_write
        from .schedule_write_plan import plan_schedule_enabled

        return await async_run_schedule_write(
            self, plan_schedule_enabled(
                map_index, plan_id, enabled, execute, confirm_write
            ),
        )

    async def async_plan_app_schedule_upload(
        self,
        *,
        map_index: int,
        plans: Sequence[Mapping[str, Any]],
        execute: bool = False,
        confirm_write: bool = False,
        chunk_size: int = SCHEDULE_CHUNK_SIZE,
    ) -> dict[str, Any]:
        """Build or execute a full schedule upload from readable plans."""
        from .client_schedule_writes import async_run_schedule_write
        from .schedule_write_plan import plan_schedule_upload

        return await async_run_schedule_write(
            self, plan_schedule_upload(
                map_index, plans, execute, confirm_write, chunk_size
            ),
        )

    async def async_get_mowing_preferences(
        self,
        *,
        include_raw: bool = False,
        map_indices: Sequence[int] | None = None,
    ) -> dict[str, Any]:
        """Return read-only mower preference settings from app actions."""
        from .client_app_reads import async_run_app_read
        from .mowing_preferences_read_plan import read_mowing_preferences

        return await async_run_app_read(self, read_mowing_preferences(
            include_raw, map_indices, deadline=time.monotonic() + 20.0,
        ))

    async def async_plan_app_mowing_preference_update(
        self,
        *,
        map_index: int,
        area_id: int | None,
        changes: Mapping[str, Any],
        execute: bool = False,
        confirm_write: bool = False,
    ) -> dict[str, Any]:
        """Build or execute a mower preference update from the current app state."""
        from .client_preference_writes import async_update_preferences

        return await async_update_preferences(
            self, map_index, area_id, changes, execute, confirm_write,
        )

    async def async_set_charging_period(
        self, *, enabled: bool | None = None, start_minutes: int | None = None,
        end_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Set and confirm the mower-native charging period."""
        from .client_settings_writes import async_write_device_settings
        from .device_settings_write_plan import plan_charging_period

        return await async_write_device_settings(self, plan_charging_period(
            enabled=enabled, start_minutes=start_minutes, end_minutes=end_minutes,
        ))

    async def async_set_do_not_disturb(
        self, *, enabled: bool | None = None, start_minutes: int | None = None,
        end_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Set and confirm the mower's Do Not Disturb window."""
        from .client_settings_writes import async_write_device_settings
        from .device_settings_write_plan import plan_do_not_disturb

        return await async_write_device_settings(self, plan_do_not_disturb(
            enabled=enabled, start_minutes=start_minutes, end_minutes=end_minutes,
        ))

    async def async_set_rain_protection(
        self, *, enabled: bool | None = None, delay_hours: int | None = None,
    ) -> dict[str, Any]:
        """Set and confirm rain protection while preserving sensitivity."""
        from .client_settings_writes import async_write_device_settings
        from .device_settings_write_plan import plan_rain_protection

        return await async_write_device_settings(self, plan_rain_protection(
            enabled=enabled, delay_hours=delay_hours,
        ))

    async def async_set_anti_theft_settings(
        self, *, lift_alarm_enabled: bool | None = None,
        off_map_alarm_enabled: bool | None = None,
        real_time_location_enabled: bool | None = None,
        pin_check_before_power_off_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Set anti-theft flags and require exact configuration readback."""
        from .client_settings_writes import async_write_device_settings
        from .device_settings_write_plan import plan_anti_theft_settings

        return await async_write_device_settings(self, plan_anti_theft_settings(
            lift_alarm_enabled=lift_alarm_enabled,
            off_map_alarm_enabled=off_map_alarm_enabled,
            real_time_location_enabled=real_time_location_enabled,
            pin_check_before_power_off_enabled=pin_check_before_power_off_enabled,
        ))

    async def async_get_device_settings(
        self, *, include_raw: bool = False,
    ) -> dict[str, Any]:
        """Return decoded mower-native device settings."""
        from .client_app_reads import async_run_app_read
        from .device_settings_read_plan import read_device_settings

        return await async_run_app_read(self, read_device_settings(include_raw))

    async def async_get_weather_protection(
        self,
        *,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        """Return read-only weather/rain protection settings from app actions."""
        from .client_app_reads import async_run_app_read
        from .device_settings_read_plan import read_device_settings

        result = await async_run_app_read(self, read_device_settings(include_raw))
        result["source"] = "app_action_weather_protection"
        return result

    async def async_get_work_log_totals(self) -> DreameLawnMowerWorkLogTotals:
        """Return mower-owned lifetime area, time, and session totals."""
        from .client_app_reads import async_read_app_action
        from .work_log import WORK_LOG_TOTALS_REQUEST, work_log_totals_from_app_data

        response = await async_read_app_action(
            self, WORK_LOG_TOTALS_REQUEST, deadline=time.monotonic() + 20.0,
        )
        return work_log_totals_from_app_data(response)

    async def async_get_maintenance_status(
        self,
        *,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        """Return read-only CMS maintenance counter state from app actions."""
        from .client_app_reads import async_run_app_read
        from .device_settings_read_plan import read_maintenance

        result = await async_run_app_read(
            self,
            read_maintenance(include_raw, model=self._descriptor.model),
        )
        return result

    async def async_plan_maintenance_reset(
        self,
        *,
        item: str,
        execute: bool = False,
        confirm_write: bool = False,
    ) -> dict[str, Any]:
        """Build or execute a guarded CMS maintenance counter reset."""
        from .client_maintenance_reset import async_reset_maintenance

        return await async_reset_maintenance(self, item, execute, confirm_write)

    async def async_get_voice_settings(
        self,
        *,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        """Return read-only voice and language settings from app actions."""
        from .client_app_reads import async_run_app_read
        from .device_settings_read_plan import read_voice

        result = await async_run_app_read(self, read_voice(include_raw))
        return result

    async def async_set_voice_language(self, voice_language: int) -> dict[str, Any]:
        """Set the mower voice language by app language-pack index."""
        from .client_voice_writes import async_write_voice
        from .voice_write_plan import write_voice_language

        return await async_write_voice(self, write_voice_language(int(voice_language)))

    async def async_set_voice_volume(self, volume: int) -> dict[str, Any]:
        """Set the mower voice volume from 0 to 100."""
        from .client_voice_writes import async_write_voice
        from .voice_write_plan import write_voice_volume

        return await async_write_voice(self, write_voice_volume(int(volume)))

    async def async_set_voice_prompts(
        self,
        prompts: Sequence[int | bool],
    ) -> dict[str, Any]:
        """Set the four mower voice prompt toggles."""
        normalized = _normalize_voice_prompt_flags(prompts)
        from .client_voice_writes import async_write_voice
        from .voice_write_plan import write_voice_prompts

        return await async_write_voice(self, write_voice_prompts(normalized))

    async def async_get_cloud_device_info(
        self,
        *,
        language: str | None = None,
    ) -> dict[str, Any] | None:
        """Fetch the raw cloud `device/info` payload used by the mobile app."""
        from .client_refresh import _run_state_worker

        deadline = time.monotonic() + _CLOUD_DEVICE_INFO_TIMEOUT_SECONDS
        cancelled = _threading.Event()

        async def read(cloud: _DreameCloudSession) -> dict[str, Any] | None:
            try:
                info = await cloud.async_get_device_info(
                    self._descriptor.did, language=language, deadline=deadline,
                )
                if info:
                    try:
                        async with asyncio.timeout(max(0, deadline - time.monotonic())):
                            await _run_state_worker(
                                lambda: self._sync_apply_cloud_device_info(
                                    info, cancelled, deadline,
                                ),
                                cancelled,
                            )
                    except TimeoutError as err:
                        raise DreameLawnMowerConnectionError(
                            "Cloud device info timed out waiting for device state."
                        ) from err
                return info
            finally:
                # Cancelling an executor await cannot stop its worker. Prevent
                # that worker from applying a response after this read ends.
                cancelled.set()

        return await self._async_cloud_read(read)

    async def async_probe_camera_stream_handshake(
        self, *, timeout: float = 6.0, interval: float = 0.75,
        operation: str = "monitor", payload_mode: str = "app_action",
    ) -> dict[str, Any]:
        """Start a short camera session and always attempt a bounded end call.

        This does not start audio, remote control, or mowing.
        """
        from .client_camera_handshake import async_camera_handshake

        return await async_camera_handshake(
            self, timeout=timeout, interval=interval,
            operation=operation, payload_mode=payload_mode,
        )

    async def async_get_camera_stream_inputs(self) -> dict[str, Any]:
        """Fetch camera provisioning through native owned cloud HTTP."""
        from .client_camera_credentials import async_camera_stream_inputs

        return await async_camera_stream_inputs(self)

    async def async_get_camera_stream_runtime_inputs(
        self,
    ) -> _CameraRuntimeInputs:
        """Normalize native provisioning with the shared runtime-input contract."""
        return _camera_stream_runtime_inputs_from_cloud_payload(
            await self.async_get_camera_stream_inputs()
        )

    async def async_probe_camera_sources(
        self, *, language: str = "en", request_device_properties: bool = True,
    ) -> dict[str, Any]:
        """Probe camera sources natively without starting a stream."""
        from .client_camera_reads import async_probe_camera_sources

        return await async_probe_camera_sources(
            self, language=language, request_device_properties=request_device_properties
        )

    async def async_set_camera_stream_enabled(self, enabled: bool) -> Any:
        """Toggle app video with a fresh safety guard before enabling."""
        from .client_camera_actions import async_set_camera_stream_enabled

        return await async_set_camera_stream_enabled(self, enabled)

    async def async_request_photo_info(self, parameters: Any = None) -> Any:
        """Request photo metadata through the native device action transport."""
        from .client_camera_actions import async_request_photo_info

        return await async_request_photo_info(self, parameters)

    async def async_get_camera_feature_support(
        self,
        *,
        refresh: bool = False,
        include_cloud: bool = True,
        language: str | None = "en",
    ) -> _CameraFeatureSupport:
        """Read cached camera capabilities and optional native cloud metadata."""
        from .client_camera_reads import async_camera_feature_support

        return await async_camera_feature_support(
            self, refresh=refresh, include_cloud=include_cloud, language=language
        )

    async def async_get_cloud_user_features(
        self,
        *,
        language: str | None = None,
    ) -> Any:
        """Fetch raw cloud feature/permit data from the mobile app endpoint."""
        return await self._async_cloud_read(
            lambda cloud: cloud.async_get_device_metadata(
                self._descriptor.did, "features", language=language,
            )
        )

    async def async_get_cloud_device_otc_info(
        self,
        *,
        language: str | None = None,
    ) -> Any:
        """Fetch read-only cloud OTC metadata from the mobile app endpoint."""
        return await self._async_cloud_read(
            lambda cloud: cloud.async_get_device_metadata(
                self._descriptor.did, "otc", language=language,
            )
        )

    async def async_get_cloud_firmware_check(
        self,
        *,
        language: str | None = None,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        """Fetch the app-approved mower firmware check payload."""
        from .client_core_helpers import _normalize_cloud_firmware_check

        async def read(cloud: _DreameCloudSession) -> dict[str, Any]:
            raw = await cloud.async_get_device_metadata(
                self._descriptor.did, "firmware", language=language,
            )
            result = _normalize_cloud_firmware_check(
                raw,
                current_version=_as_optional_text(
                    getattr(
                        getattr(self._device, "info", None), "firmware_version", None,
                    )
                ),
            )
            if include_raw:
                result["raw"] = _json_safe(raw, max_depth=4)
            return result

        return await self._async_cloud_read(read)

    async def async_approve_firmware_update(
        self,
        *,
        language: str | None = None,
    ) -> dict[str, Any]:
        """Trigger the cloud firmware approval step used by the mobile app."""
        from .firmware_approval import firmware_approval_result

        async def approve(cloud: _DreameCloudSession) -> dict[str, Any]:
            raw = await cloud.async_approve_firmware_update(
                self._descriptor.did, language,
            )
            return firmware_approval_result(raw)

        return await self._async_cloud_read(approve)

    async def async_get_app_plugin_version(
        self,
        *,
        app_version_code: int = 2050300,
        os: int = 1,
    ) -> Any:
        """Fetch read-only mobile plugin metadata for this mower model."""
        return await self._async_cloud_read(
            lambda cloud: cloud.async_get_app_plugin_version(
                self._descriptor.model, app_version_code, os,
            )
        )

    async def async_get_app_maps(
        self,
        *,
        chunk_size: int = 400,
        include_payload: bool = False,
        include_objects: bool = True,
        include_object_urls: bool = False,
    ) -> dict[str, Any]:
        """Fetch mower-native app map payloads through read-only app commands."""
        from .client_map_reads import async_read_maps

        return await async_read_maps(
            self, chunk_size=chunk_size, include_payload=include_payload,
            include_objects=include_objects, include_object_urls=include_object_urls,
        )

    async def async_get_app_backup_map(
        self,
        index: int,
        *,
        chunk_size: int = 400,
        include_payload: bool = False,
    ) -> dict[str, Any]:
        """Inspect a verified backup with the shared serialized read-only transport.

        Raw geometry is omitted unless explicitly requested. This does not
        restore a backup or change the active map.
        """
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            raise ValueError("Backup map index must be a non-negative integer.")
        from .client_map_reads import async_read_maps

        return await async_read_maps(
            self,
            chunk_size=chunk_size,
            include_payload=include_payload,
            include_objects=False,
            include_object_urls=False,
            backup_index=index,
        )

    async def async_get_current_app_map_index(self) -> int | None:
        """Read the active map index without downloading map payloads."""
        from .client_app_reads import async_read_app_action
        from .client_map_helpers import _current_app_map_index

        response = await async_read_app_action(
            self, {"m": "g", "t": "MAPL"}, deadline=time.monotonic() + 20,
        )
        return _current_app_map_index(response)

    async def async_get_batch_schedules(
        self,
        *,
        include_raw: bool = False,
        map_index_hint: int | None = None,
        discover_map_index: bool = True,
        timeout: float = _SCHEDULE_READ_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Fetch and decode schedule data from batch device data."""
        from .client_batch_reads import async_read_batch_schedules

        timeout = _validate_positive_number(timeout, "batch schedule timeout")
        return await async_read_batch_schedules(
            self,
            include_raw=include_raw,
            map_index_hint=map_index_hint,
            discover_map_index=discover_map_index,
            timeout=timeout,
        )

    async def async_get_batch_mowing_preferences(
        self,
        *,
        include_raw: bool = False,
        map_indices: Sequence[int] | None = None,
        map_index_hints: Sequence[int] | None = None,
        map_slot_index_hints: Sequence[int] | None = None,
    ) -> dict[str, Any]:
        """Fetch and decode mower preferences from batch device data."""
        async def read(cloud: _DreameCloudSession) -> dict[str, Any]:
            data = await cloud.async_get_batch_device_datas(
                self._descriptor.did, _batch_settings_keys(),
            )
            return decode_batch_mowing_preferences(
                data, include_raw=include_raw, map_indices=map_indices,
                map_index_hints=map_index_hints,
                map_slot_index_hints=map_slot_index_hints,
            )

        return await self._async_cloud_read(read)

    async def async_get_batch_ota_info(
        self,
        *,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        """Fetch and decode OTA state from batch device data."""
        async def read(cloud: _DreameCloudSession) -> dict[str, Any]:
            data = await cloud.async_get_batch_device_datas(
                self._descriptor.did, _batch_ota_keys(),
            )
            return decode_batch_ota_info(data, include_raw=include_raw)

        return await self._async_cloud_read(read)

    async def async_get_debug_ota_catalog(
        self,
        *,
        model_name: str | None = None,
        current_version: str | None = None,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        """Reject retired catalog reads without accessing the device or network.

        The former catalog source is no longer trusted. The method remains
        callable so existing diagnostic callers receive an explicit error.
        """
        raise DreameLawnMowerConnectionError(
            "Debug OTA catalog disabled: the source is no longer trusted."
        )

    async def async_get_app_map_objects(
        self,
        *,
        include_urls: bool = False,
    ) -> dict[str, Any]:
        """Fetch read-only 3D map object metadata from the app command path."""
        from .client_map_object_reads import async_read_map_objects

        return await async_read_map_objects(self, include_urls=include_urls)

    async def async_download_app_map_point_cloud(
        self,
        *,
        map_index: int = 0,
        allow_stored: bool = False,
        allow_unscoped_stored: bool | None = None,
        timeout: float = 45.0,
        poll_interval: float = 2.0,
        download_timeout: float = 60.0,
        max_bytes: int = DEFAULT_POINT_CLOUD_MAX_BYTES,
    ) -> DreameLawnMowerPointCloudDownload:
        """Download a stored or freshly generated mower app-map point cloud."""
        if allow_unscoped_stored is None:
            allow_unscoped_stored = allow_stored
        else:
            allow_unscoped_stored = allow_stored and allow_unscoped_stored
        timeout = _validate_positive_number(timeout, "generation timeout")
        preflight_timeout = (
            _POINT_CLOUD_STORED_PREFLIGHT_BUDGET_SECONDS
            if allow_stored
            else _POINT_CLOUD_GENERATION_PREFLIGHT_BUDGET_SECONDS
        )
        operation_timeout = (
            timeout + _POINT_CLOUD_CLOUD_SETUP_TIMEOUT_SECONDS + preflight_timeout
        )
        deadline = time.monotonic() + operation_timeout
        worker: asyncio.Task[DreameLawnMowerPointCloudDownload] | None = None
        trace = _PointCloudTrace()
        trace.record("queue")
        trace_token = _active_point_cloud_trace.set(trace)
        timeout_scope = asyncio.timeout(operation_timeout)
        try:
            async with timeout_scope:
                from .client_point_cloud_async import async_generate_point_cloud

                async def download() -> DreameLawnMowerPointCloudDownload:
                    return await async_generate_point_cloud(
                        self,
                        map_index=map_index,
                        timeout=timeout,
                        poll_interval=poll_interval,
                        download_timeout=download_timeout,
                        max_bytes=max_bytes,
                        deadline=deadline,
                        allow_stored=allow_stored,
                        allow_unscoped_stored=allow_unscoped_stored,
                    )

                def completed(task: asyncio.Task[Any]) -> None:
                    self._cloud_read_tasks.discard(task)
                    if not task.cancelled():
                        task.exception()

                with self._device_ownership_lock:
                    if self._closing:
                        raise DreameLawnMowerConnectionError("Client is closing")
                    worker = asyncio.create_task(download())
                    # Caller cancellation is prompt; shutdown still owns any
                    # CPU worker until cancellation cleanup has drained it.
                    self._cloud_read_tasks.add(worker)
                    worker.add_done_callback(completed)
                return await asyncio.shield(worker)
        except (TimeoutError, _RequestsTimeout) as err:
            if worker is not None:
                worker.cancel()
            outer_expired = timeout_scope.expired()
            trace.record("outer_timeout" if outer_expired else "worker_timeout")
            raise DreameLawnMowerPointCloudError(
                "Point-cloud generation timed out.",
                code="point_cloud_timeout",
                stage="generation",
                public_message=(
                    f"The mower did not finish the 3D map request within "
                    f"{timeout:g} seconds."
                ),
                timeout_seconds=timeout,
                retry_after_seconds=10,
                diagnostic_context=trace.snapshot(complete=not outer_expired),
            ) from err
        except DreameLawnMowerPointCloudError as err:
            trace.record("failed", err.diagnostic_context)
            err.diagnostic_context.update(trace.snapshot(complete=True))
            raise
        except Exception as err:
            # Unknown transport/parser failures still need the observations
            # preceding them, without publishing a raw exception message.
            kind = type(err).__name__
            trace.record(
                "failed",
                {
                    "exception_kind": kind
                    if kind
                    in {
                        "KeyError",
                        "TypeError",
                        "ValueError",
                        "AttributeError",
                        "RuntimeError",
                        "OSError",
                        "ConnectionError",
                    }
                    else "other"
                },
            )
            raise DreameLawnMowerPointCloudError(
                "The point-cloud operation failed unexpectedly.",
                code="point_cloud_failed",
                stage="generation",
                diagnostic_context=trace.snapshot(complete=True),
            ) from err
        except asyncio.CancelledError:
            if worker is not None:
                worker.cancel()
            raise
        finally:
            _active_point_cloud_trace.reset(trace_token)

    async def async_get_cloud_properties(
        self,
        keys: str | Sequence[str],
    ) -> Any:
        """Fetch raw cloud property values from the `iotstatus/props` endpoint."""
        normalized_keys = self._normalize_cloud_property_keys(keys)
        return await self._async_cloud_read(
            lambda cloud: cloud.async_get_properties(
                self._descriptor.did, normalized_keys,
            )
        )

    async def async_scan_cloud_properties(
        self,
        *,
        keys: str | Sequence[str] | None = None,
        siids: Sequence[int] | None = None,
        piid_start: int = 1,
        piid_end: int = 25,
        chunk_size: int = 50,
        language: str = "en",
        only_values: bool = True,
        include_key_definition: bool = True,
    ) -> dict[str, Any]:
        """Scan cloud properties in chunks and return normalized results."""
        from .client_property_scan import async_scan_properties

        return await async_scan_properties(
            self, keys=keys, siids=siids, piid_start=piid_start, piid_end=piid_end,
            chunk_size=chunk_size, language=language, only_values=only_values,
            include_key_definition=include_key_definition,
        )

    async def async_get_cloud_device_list_page(
        self,
        *,
        current: int = 1,
        size: int = 20,
        language: str | None = "en",
        master: bool | None = None,
        shared_status: int | None = None,
    ) -> dict[str, Any] | None:
        """Fetch the raw cloud `device/listV2` page used by the mobile app."""
        return await self._async_cloud_read(
            lambda cloud: cloud.async_get_device_list_page(
                current=current, size=size, language=language,
                master=master, shared_status=shared_status,
            )
        )

    async def _async_cloud_read[ReadResult](
        self,
        read: _typing.Callable[
            [_DreameCloudSession], _typing.Coroutine[Any, Any, ReadResult]
        ],
    ) -> ReadResult:
        """Own one native read from session creation through cancellation cleanup."""
        if self._closing:
            raise DreameLawnMowerConnectionError("Client is closing")
        if self._native_updates is None:
            from .client_update_scheduler import NativeDeviceUpdates

            self._native_updates = NativeDeviceUpdates(self)
        if self._async_cloud is None:
            if self._http_session is None:
                self._http_session = _ClientSession(trust_env=True)
            self._async_cloud = _DreameCloudSession(
                self._http_session,
                username=self._username,
                password=self._password,
                country=self._country,
                account_type=self._account_type,
            )
        task = asyncio.create_task(read(self._async_cloud))
        self._cloud_read_tasks.add(task)
        try:
            return await task
        finally:
            self._cloud_read_tasks.discard(task)

    async def async_get_cloud_key_definition(
        self,
        *,
        language: str | None = "en",
    ) -> dict[str, Any]:
        """Fetch the public device status translation JSON advertised by cloud."""
        from .client_public_reads import async_read_key_definition

        return await async_read_key_definition(self, language=language)

    async def async_probe_map_sources(
        self,
        *,
        timeout: float = 6.0,
        interval: float = 0.5,
        language: str = "en",
    ) -> dict[str, Any]:
        """Probe known read-only map sources and return a JSON-safe payload."""
        from .client_map_probe_reads import async_probe_maps

        return await async_probe_maps(
            self, timeout=timeout, interval=interval, language=language,
        )

    async def async_close(self) -> None:
        """Disconnect long-lived device resources."""
        with self._device_ownership_lock:
            self._closing = True
        if self._native_updates is not None:
            self._native_updates.close()
        # Stop native reads before releasing an owned pool. A borrowed HA pool
        # remains usable by other integrations after this client has closed.
        reads = tuple(self._cloud_read_tasks)
        for task in reads:
            task.cancel()
        try:
            if reads:
                await asyncio.gather(*reads, return_exceptions=True)
        finally:
            try:
                if self._owns_http_session and self._http_session is not None:
                    await self._http_session.close()
            finally:
                # Cancellation or a pool-close failure must still initiate
                # cleanup of the legacy device's listener and MQTT resources.
                with self._device_ownership_lock:
                    device = self._device
                    self._device = None
                if device is not None:
                    try:
                        device.listen(None)
                        await self._async_disconnect_device(device)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        with self._device_ownership_lock:
                            if self._device is None:
                                self._device = device
                        raise

    async def _async_disconnect_device(self, device: Any) -> None:
        """Finish both transport owners before propagating cancellation."""
        async def cleanup() -> None:
            try:
                mqtt_owner = self._native_mqtt_connection
                if mqtt_owner is not None:
                    await mqtt_owner.async_close()
            finally:
                await self._async_disconnect_legacy_device(device)

        task = asyncio.create_task(cleanup())
        interrupted = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                interrupted = True
        task.result()
        if interrupted:
            raise asyncio.CancelledError

    async def _async_disconnect_legacy_device(self, device: Any) -> None:
        """Bound device disconnect without retaining HA's default executor."""
        loop = asyncio.get_running_loop()
        completed: asyncio.Future[None] = loop.create_future()

        def settle(error: Exception | None) -> None:
            if completed.done():
                return
            if error is None:
                completed.set_result(None)
            else:
                completed.set_exception(error)

        def disconnect() -> None:
            error: Exception | None = None
            try:
                device.disconnect()
            except Exception as err:  # noqa: BLE001 - return on the event loop
                error = err
            try:
                loop.call_soon_threadsafe(settle, error)
            except RuntimeError:
                pass

        worker = _threading.Thread(
            target=disconnect,
            name="dreame-device-disconnect",
            daemon=True,
        )
        worker.start()
        try:
            async with asyncio.timeout(_DEVICE_DISCONNECT_TIMEOUT_SECONDS):
                await completed
        except TimeoutError:
            completed.cancel()
            _LOGGER.warning(
                "Device disconnect did not finish within %.1f seconds; "
                "continuing shutdown while its daemon worker drains.",
                _DEVICE_DISCONNECT_TIMEOUT_SECONDS,
            )
