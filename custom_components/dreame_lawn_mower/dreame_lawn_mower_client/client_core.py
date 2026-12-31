"""Core reusable client runtime and cloud-device operations."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from threading import Event, RLock
from typing import TYPE_CHECKING, Any

from .app_protocol import (
    MOWER_BLUETOOTH_PROPERTY_KEY,
    MOWER_RAW_STATUS_PROPERTY_KEY,
    MOWER_RUNTIME_STATUS_PROPERTY_KEY,
    MOWER_STATE_PROPERTY_KEY,
    decode_mower_status_blob,
    mower_state_key,
)
from .client_constants import (
    CLOUD_PRESENCE_REFRESH_INTERVAL as _CLOUD_PRESENCE_REFRESH_INTERVAL,
)
from .client_core_helpers import (
    _merge_error_text,
    _normalize_cloud_firmware_check,
    _operation_property_summary,
    _operation_snapshot_summary,
    _validate_remote_control_step,
)
from .client_shared_helpers import (
    _property_entry_received_at,
)
from .client_transport import _DreameLawnMowerClientTransport
from .cloud_session import DreameCloudSession
from .device_types import DreameMowerTaskStatus
from .exceptions import (
    DeviceException,
    DreameLawnMowerCommandRejectedError,
    DreameLawnMowerConnectionError,
    InvalidActionException,
)
from .exceptions import (
    DreameLawnMowerError as DreameLawnMowerError,
)
from .firmware_approval import firmware_approval_result
from .models import (
    DreameLawnMowerFirmwareUpdateSupport,
    DreameLawnMowerMapView,
    DreameLawnMowerRemoteControlSupport,
    DreameLawnMowerSnapshot,
    DreameLawnMowerStatusBlob,
    firmware_update_support_from_device,
    remote_control_block_reason,
    snapshot_from_device,
)
from .mowing_tasks import (
    MowingTaskResponseError,
    build_edge_mowing_request,
    build_maintenance_point_request,
    build_spot_mowing_request,
    build_zone_mowing_request,
    client_task_result,
    ensure_mowing_task_succeeded,
)
from .payload_utils import (
    _as_optional_text,
    _json_safe,
    _lower_enum_name,
)
from .runtime_state import (
    DOCKED_TASK_POLL_MODEL,
    RESUME_MOWING_REQUEST,
    _numeric_event_at,
    needs_docked_task_evidence,
    snapshot_with_heartbeat_task_state,
)
from .schedule_start import fresh_fault_clear

if TYPE_CHECKING:
    from .device import DreameMowerDevice
    from .device_property_read import LidaxVideoStateRead
    from .map_visuals import MapRenderStyle


_MUTATION_CONFIRMATION_DELAYS_SECONDS = (0.5, 1.5, 3.0)


def _decoded_realtime_status_blob(
    device: Any,
    property_key: str,
) -> DreameLawnMowerStatusBlob | None:
    """Decode one cached realtime status property with its own timestamp."""
    realtime_entry = (getattr(device, "realtime_properties", {}) or {}).get(
        property_key
    )
    if not isinstance(realtime_entry, Mapping):
        return None
    decoded = decode_mower_status_blob(
        realtime_entry.get("value"),
        source="realtime",
        property_key=property_key,
    )
    if decoded is None:
        return None
    return replace(
        decoded,
        received_at=_property_entry_received_at(realtime_entry),
    )


def _raw_runtime_state_signature(
    snapshot: DreameLawnMowerSnapshot,
) -> tuple[Any, ...]:
    """Return the safety-relevant property state before heartbeat correction."""
    return (
        snapshot.state,
        snapshot.activity,
        snapshot.task_status,
        snapshot.mowing_session_active,
        snapshot.started,
        snapshot.raw_started,
        snapshot.paused,
        snapshot.mowing,
        snapshot.returning,
        snapshot.raw_returning,
        snapshot.docked,
        snapshot.raw_docked,
        snapshot.charging,
        snapshot.raw_charging,
    )


def _device_start_session_identity(device: Any) -> bool | None:
    """Return the cached start-versus-resume branch used by the device."""
    from .device_types import DreameMowerTaskStatus

    status = device.status
    resumes_special_task = bool(
        getattr(status, "fast_mapping_paused", False)
        or getattr(status, "returning_paused", False)
        or (
            getattr(getattr(device, "capability", None), "cruising", False)
            and getattr(status, "cruising_paused", False)
        )
    )
    task_status = getattr(status, "task_status", None)
    started = getattr(status, "started", None)
    if resumes_special_task:
        return False
    if task_status is None or task_status is DreameMowerTaskStatus.UNKNOWN:
        return None
    if started is not None:
        return not bool(started)
    return None


class _DreameLawnMowerClientCoreMixin(_DreameLawnMowerClientTransport):
    if TYPE_CHECKING:
        # Native refresh dispatch belongs to the complete client.
        async def _async_update_device(
            self, *, force_request_properties: bool = False,
            deadline: float | None = None,
            video_read: LidaxVideoStateRead | None = None,
        ) -> DreameMowerDevice: ...

        # Implemented by the map mixin on the concrete client.
        def _sync_refresh_map_view(
            self, timeout: float, interval: float, label_scale: float = 1.0,
            style: MapRenderStyle | None = None,
        ) -> DreameLawnMowerMapView: ...

    _latest_snapshot: DreameLawnMowerSnapshot | None
    _lidax_video_observation: (
        tuple[DreameMowerDevice, LidaxVideoStateRead] | None
    ) = None
    _runtime_geometry_lock: RLock
    _latest_cloud_device_info: Mapping[str, Any] | None
    _cloud_device_info_refreshed_at: float
    _cloud_device_info_error: DreameLawnMowerError | None
    _polled_docked_heartbeat: (
        tuple[DreameMowerDevice, int, dict[str, Any] | None, DreameLawnMowerStatusBlob]
        | None
    ) = None

    async def _async_reconcile_ambiguous_mutation(
        self,
        label: str,
        original_error: DreameLawnMowerConnectionError,
        confirmed: Callable[[DreameLawnMowerSnapshot], bool],
    ) -> None:
        """Confirm a once-dispatched mutation without risking a duplicate send."""
        for delay in _MUTATION_CONFIRMATION_DELAYS_SECONDS:
            await asyncio.sleep(delay)
            try:
                snapshot = await self._async_refresh_authoritative_snapshot()
            except DreameLawnMowerConnectionError:
                continue
            if confirmed(snapshot):
                return
        raise DreameLawnMowerConnectionError(
            f"The mower may have received the {label} request, but its state "
            "could not be confirmed after the connection was interrupted. "
            "Refresh the mower state before trying again."
        ) from original_error

    async def _async_refresh_authoritative_snapshot(
        self,
        *,
        deadline: float | None = None,
        for_video: bool = False,
    ) -> DreameLawnMowerSnapshot:
        """Force properties and apply heartbeat reconciliation before decisions."""
        from .client_refresh import _run_state_worker
        from .client_state_reads import read_locked_device_state
        from .device_property_read import LidaxVideoStateRead
        from .models import LIDAX_ULTRA_1200_MODEL

        cancelled = Event()
        video_read = (
            LidaxVideoStateRead()
            if for_video and self._descriptor.model == LIDAX_ULTRA_1200_MODEL
            else None
        )

        async def read(_cloud: DreameCloudSession) -> DreameLawnMowerSnapshot:
            try:
                if video_read is not None:
                    device = await self._async_update_device(
                        force_request_properties=True, deadline=deadline,
                        video_read=video_read,
                    )
                else:
                    device = await self._async_update_device(
                        force_request_properties=True, deadline=deadline,
                    )

                def require_active() -> None:
                    if cancelled.is_set() or self._closing:
                        raise DreameLawnMowerConnectionError("Client is closing")
                    if deadline is not None and time.monotonic() >= deadline:
                        raise DreameLawnMowerConnectionError(
                            "Authoritative snapshot timed out"
                        )
                    if self._device is not device:
                        raise DreameLawnMowerConnectionError(
                            "Device changed during snapshot"
                        )

                def snapshot_of(current: DreameMowerDevice) -> DreameLawnMowerSnapshot:
                    fresh_task_state = True
                    if video_read is not None:
                        fresh_task_state = video_read.use_task_evidence(current)
                        self._lidax_video_observation = (
                            None if fresh_task_state else (current, video_read)
                        )
                    return self._snapshot_from_device(
                        current, fresh_task_state=fresh_task_state,
                    )

                def build_snapshot() -> DreameLawnMowerSnapshot:
                    return read_locked_device_state(
                        device, snapshot_of, require_active,
                    )

                async with asyncio.timeout(
                    None if deadline is None else max(0, deadline - time.monotonic())
                ):
                    snapshot = await _run_state_worker(build_snapshot, cancelled)
                if self._closing:
                    raise DreameLawnMowerConnectionError("Client is closing")
                if deadline is not None and time.monotonic() >= deadline:
                    raise DreameLawnMowerConnectionError(
                        "Authoritative snapshot timed out"
                    )
                return snapshot
            except TimeoutError as err:
                raise DreameLawnMowerConnectionError(
                    "Authoritative snapshot timed out"
                ) from err
            finally:
                cancelled.set()

        return await self._async_cloud_read(read)



    def _sync_update_device(
        self,
        force_request_properties: bool = False,
        *,
        deadline: float | None = None,
    ) -> DreameMowerDevice:
        device = self._ensure_device()
        try:
            if force_request_properties:
                if deadline is None:
                    device.update(force_request_properties=True)
                else:
                    device.update(
                        force_request_properties=True,
                        deadline=deadline,
                    )
            else:
                if deadline is None:
                    device.update()
                else:
                    device.update(deadline=deadline)
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err
        return device

    def _snapshot_from_device(
        self,
        device: Any,
        *,
        fresh_task_state: bool = False,
        retain_docked_idle: bool = False,
        fallback_status_blob: DreameLawnMowerStatusBlob | None = None,
    ) -> DreameLawnMowerSnapshot:
        """Normalize one coherent device state and retain recovery context."""
        state_lock = getattr(device, "_state_lock", None)
        state_context = state_lock if state_lock is not None else nullcontext()
        with state_context:
            snapshot = snapshot_from_device(
                self._descriptor,
                device,
                previous_snapshot=getattr(self, "_latest_snapshot", None),
            )
            video_observation = self._lidax_video_observation
            if not fresh_task_state and video_observation is not None:
                source_device, video_read = video_observation
                if source_device is device and video_read.matches_live_state(device):
                    snapshot = replace(
                        snapshot, _confirmed_outside_station_at=video_read.requested_at,
                    )
                else:
                    self._lidax_video_observation = None
            observed_at = time.time()
            runtime_signature = _raw_runtime_state_signature(snapshot)
            if getattr(self, "_raw_runtime_state_signature", None) != runtime_signature:
                self._raw_runtime_state_signature = runtime_signature
                self._raw_runtime_state_observed_at = observed_at
            active_state_observed_at = getattr(
                self,
                "_raw_runtime_state_observed_at",
                observed_at,
            )
            status_blob = None
            if fresh_task_state:
                evidence = getattr(device, "_fresh_task_state", None)
                if not isinstance(evidence, Mapping):
                    raise DreameLawnMowerConnectionError(
                        "Fresh mower task state was not acquired."
                    )
                heartbeat = evidence.get("heartbeat")
                snapshot = replace(
                    snapshot,
                    _scheduled_fault_read=(
                        (evidence["read_generation"], evidence["requested_monotonic"])
                        if fresh_fault_clear(device, snapshot, evidence) else None
                    ),
                )
                if isinstance(heartbeat, Mapping):
                    status_blob = decode_mower_status_blob(
                        heartbeat.get("value"),
                        source="property_read",
                        property_key=MOWER_RAW_STATUS_PROPERTY_KEY,
                    )
                    if status_blob is not None:
                        status_blob = replace(
                            status_blob,
                            received_at=_property_entry_received_at(
                                {"last_seen": evidence.get("received_at")}
                            ),
                        )
                        active_state_observed_at = evidence["received_at"]
                else:
                    # An older idle heartbeat must not clear newly read legacy
                    # paused tasks merely because the physical mower is docked.
                    try:
                        legacy_value = evidence.get("legacy_task_status")
                        legacy_task = (
                            DreameMowerTaskStatus(legacy_value)
                            if legacy_value is not None
                            else DreameMowerTaskStatus.UNKNOWN
                        )
                    except (ValueError, TypeError):
                        legacy_task = DreameMowerTaskStatus.UNKNOWN
                    active = (
                        None
                        if legacy_task is DreameMowerTaskStatus.UNKNOWN
                        else legacy_task is not DreameMowerTaskStatus.COMPLETED
                    )
                    snapshot = replace(
                        snapshot,
                        mowing_session_active=active,
                        task_resumable=active,
                        task_status_source="fresh_legacy_properties",
                    )
            else:
                status_blob = _decoded_realtime_status_blob(
                    device,
                    MOWER_RAW_STATUS_PROPERTY_KEY,
                ) or fallback_status_blob
            state_changed_at = None
            if retain_docked_idle and needs_docked_task_evidence(snapshot):
                realtime = device.realtime_properties
                state_entry = realtime.get(MOWER_STATE_PROPERTY_KEY)
                mqtt_change = snapshot.state_event_at
                if (
                    isinstance(state_entry, Mapping) and mower_state_key(
                        state_entry.get("value"), model=snapshot.descriptor.model,
                    ) == snapshot.state
                ):
                    changed_at = _numeric_event_at(state_entry.get("changed_at"))
                    if changed_at is not None:
                        mqtt_change = changed_at
                state_changed_at = max(
                    (at for at in (mqtt_change, device._task_state_changed_at)
                     if at is not None),
                    default=None,
                )
                if status_blob is not None:
                    heartbeat_entry = realtime.get(MOWER_RAW_STATUS_PROPERTY_KEY, {})
                    if (
                        status_blob.source == "realtime"
                        and heartbeat_entry.get("source") == "property_read"
                    ):
                        status_blob = replace(status_blob, source="property_read")
                    if (
                        status_blob.mowing_session_active is False
                        and device.status.running
                    ):
                        status_blob = None
            if status_blob is not None:
                snapshot = snapshot_with_heartbeat_task_state(
                    snapshot,
                    status_blob,
                    observed_at=observed_at,
                    active_state_observed_at=active_state_observed_at,
                    retain_docked_idle=retain_docked_idle,
                    state_changed_at=state_changed_at,
                )
            polled = getattr(self, "_polled_docked_heartbeat", None)
            if not fresh_task_state and polled is not None:
                source_device, generation, realtime_heartbeat, heartbeat = polled
                if (
                    source_device is device
                    and generation == getattr(device, "_mqtt_generation", None)
                    and realtime_heartbeat is device.realtime_properties.get(
                        MOWER_RAW_STATUS_PROPERTY_KEY
                    )
                    and needs_docked_task_evidence(snapshot)
                    and not device.status.running
                ):
                    snapshot = snapshot_with_heartbeat_task_state(
                        snapshot, heartbeat, observed_at=observed_at,
                        active_state_observed_at=active_state_observed_at,
                        retain_docked_idle=retain_docked_idle,
                        state_changed_at=state_changed_at,
                    )
                else:
                    self._polled_docked_heartbeat = None
        with self._runtime_geometry_lock:
            self._latest_snapshot = snapshot
        return snapshot

    def _display_snapshot_from_device(
        self, device: DreameMowerDevice, *,
        fallback_status_blob: DreameLawnMowerStatusBlob | None = None,
    ) -> DreameLawnMowerSnapshot:
        """Allow the longer docked idle window for status reporting."""
        if self._descriptor.model == DOCKED_TASK_POLL_MODEL:
            return self._snapshot_from_device(
                device, retain_docked_idle=True,
                fallback_status_blob=fallback_status_blob,
            )
        return self._snapshot_from_device(device)

    def _sync_get_remote_control_support(
        self,
        refresh: bool = False,
    ) -> DreameLawnMowerRemoteControlSupport:
        if refresh:
            device = self._sync_update_device()
        else:
            device = self._ensure_device()

        return self._remote_control_support_from_device(device)

    def _remote_control_support_from_device(
        self, device: Any,
    ) -> DreameLawnMowerRemoteControlSupport:
        try:
            from .device_types import DreameMowerProperty, DreameMowerStatus
        except ImportError:
            return DreameLawnMowerRemoteControlSupport(
                supported=False,
                reason="Remote-control protocol types are unavailable.",
            )

        mapping = getattr(device, "property_mapping", {}).get(
            DreameMowerProperty.REMOTE_CONTROL
        )
        state = _lower_enum_name(
            getattr(getattr(device, "status", None), "state", None)
        )
        status_obj = getattr(getattr(device, "status", None), "status", None)
        status = _lower_enum_name(status_obj)
        active = bool(
            getattr(device, "_remote_control", False)
            or status_obj is DreameMowerStatus.REMOTE_CONTROL
            or status == "remote_control"
            or state == "remote_control"
        )
        state_safe: bool | None = None
        state_block_reason: str | None = None
        if mapping:
            snapshot = self._snapshot_from_device(device)
            state_block_reason = remote_control_block_reason(snapshot)
            state_safe = state_block_reason is None

        if not mapping:
            return DreameLawnMowerRemoteControlSupport(
                supported=False,
                active=active,
                state=state,
                status=status,
                reason="Remote-control property mapping is not available.",
            )

        if bool(getattr(getattr(device, "status", None), "fast_mapping", False)):
            state_safe = False
            state_block_reason = "Remote control is blocked while fast mapping."
            return DreameLawnMowerRemoteControlSupport(
                supported=False,
                active=active,
                state_safe=state_safe,
                state_block_reason=state_block_reason,
                siid=mapping.get("siid"),
                piid=mapping.get("piid"),
                state=state,
                status=status,
                reason=state_block_reason,
            )

        return DreameLawnMowerRemoteControlSupport(
            supported=True,
            active=active,
            state_safe=state_safe,
            state_block_reason=state_block_reason,
            siid=mapping.get("siid"),
            piid=mapping.get("piid"),
            state=state,
            status=status,
        )

    def _sync_remote_control_move_step(
        self,
        rotation: int,
        velocity: int,
        prompt: bool | None,
    ) -> Any:
        _validate_remote_control_step(rotation=rotation, velocity=velocity)
        if rotation or velocity:
            # Movement must never be authorized by a cached snapshot. A stop
            # remains available even when the link or safety refresh fails.
            self._sync_update_device(force_request_properties=True)
        support = self._sync_get_remote_control_support(refresh=False)
        if not support.supported:
            reason = support.reason or "Remote control is not supported."
            raise DreameLawnMowerConnectionError(reason)
        if (rotation or velocity) and support.state_block_reason:
            raise DreameLawnMowerConnectionError(support.state_block_reason)

        device = self._ensure_device()
        try:
            return device.remote_control_move_step(
                rotation=rotation,
                velocity=velocity,
                prompt=prompt,
            )
        except (DeviceException, InvalidActionException) as err:
            raise DreameLawnMowerConnectionError(str(err)) from err

    def _sync_get_firmware_update_support(
        self,
        refresh: bool = False,
        include_cloud: bool = True,
        include_debug_ota_catalog: bool = False,
        language: str | None = "en",
    ) -> DreameLawnMowerFirmwareUpdateSupport:
        if refresh:
            device = self._sync_update_device()
        else:
            device = self._ensure_device()

        cloud_device_info = None
        cloud_device_list_page = None
        cloud_firmware_check = None
        batch_ota_info = None
        debug_ota_catalog = None
        cloud_error = None
        if include_cloud:
            try:
                cloud_device_info = self._sync_get_cloud_device_info(language)
            except DreameLawnMowerConnectionError as err:
                cloud_error = _merge_error_text(
                    cloud_error,
                    "cloud_device_info",
                    str(err),
                )
            try:
                cloud_device_list_page = self._sync_get_cloud_device_list_page(
                    current=1,
                    size=20,
                    language=language,
                    master=None,
                    shared_status=None,
                )
            except DreameLawnMowerConnectionError as err:
                cloud_error = _merge_error_text(
                    cloud_error,
                    "cloud_device_list_page",
                    str(err),
                )
            try:
                cloud_firmware_check = self._sync_get_cloud_firmware_check(language)
            except DreameLawnMowerConnectionError as err:
                cloud_error = _merge_error_text(
                    cloud_error,
                    "cloud_firmware_check",
                    str(err),
                )
        try:
            batch_ota_info = self._sync_get_batch_ota_info()
        except DreameLawnMowerConnectionError as err:
            cloud_error = _merge_error_text(
                cloud_error,
                "batch_ota_info",
                str(err),
            )
        if include_debug_ota_catalog:
            try:
                debug_ota_catalog = self._sync_get_debug_ota_catalog(
                    current_version=_as_optional_text(
                        getattr(getattr(device, "info", None), "firmware_version", None)
                    )
                )
            except DreameLawnMowerConnectionError as err:
                debug_ota_catalog = {
                    "source": "debug_ota_catalog",
                    "available": False,
                    "status": "disabled",
                    "reason": "source_no_longer_trusted",
                    "errors": [{"stage": "disabled", "error": str(err)}],
                }

        return firmware_update_support_from_device(
            device,
            cloud_device_info=cloud_device_info,
            cloud_device_list_page=cloud_device_list_page,
            cloud_firmware_check=cloud_firmware_check,
            batch_ota_info=batch_ota_info,
            debug_ota_catalog=debug_ota_catalog,
            cloud_error=cloud_error,
        )

    def _sync_get_status_blob(
        self,
        refresh: bool = False,
        include_cloud: bool = True,
    ) -> DreameLawnMowerStatusBlob | None:
        return self._sync_get_decoded_status_blob(
            MOWER_RAW_STATUS_PROPERTY_KEY,
            refresh=refresh,
            include_cloud=include_cloud,
        )

    def _sync_get_runtime_status_blob(
        self,
        refresh: bool = False,
        include_cloud: bool = True,
    ) -> DreameLawnMowerStatusBlob | None:
        return self._sync_get_decoded_status_blob(
            MOWER_RUNTIME_STATUS_PROPERTY_KEY,
            refresh=refresh,
            include_cloud=include_cloud,
        )

    def _sync_get_bluetooth_connected(
        self,
        refresh: bool = False,
        include_cloud: bool = True,
    ) -> bool | None:
        if refresh:
            device = self._sync_update_device()
        else:
            device = self._ensure_device()

        cached = self._bluetooth_connected_from_device(device)
        if cached is not None or not include_cloud:
            return cached
        response = self._sync_get_cloud_properties(MOWER_BLUETOOTH_PROPERTY_KEY)
        return self._decode_cloud_bluetooth(response)

    def _bluetooth_connected_from_device(self, device: Any) -> bool | None:
        realtime_entry = (getattr(device, "realtime_properties", {}) or {}).get(
            MOWER_BLUETOOTH_PROPERTY_KEY
        )
        if isinstance(realtime_entry, Mapping):
            parsed = self._coerce_property_bool(realtime_entry.get("value"))
            if parsed is not None:
                return parsed

        return None

    def _decode_cloud_bluetooth(self, response: Any) -> bool | None:
        for entry in self._normalize_cloud_property_entries(response):
            if str(entry.get("key", "")) != MOWER_BLUETOOTH_PROPERTY_KEY:
                continue
            parsed = self._coerce_property_bool(entry.get("value"))
            if parsed is not None:
                return parsed
        return None

    def _sync_get_decoded_status_blob(
        self,
        property_key: str,
        *,
        refresh: bool,
        include_cloud: bool,
    ) -> DreameLawnMowerStatusBlob | None:
        if refresh:
            device = self._sync_update_device()
        else:
            device = self._ensure_device()

        decoded = _decoded_realtime_status_blob(device, property_key)
        if decoded is not None:
            return decoded

        if not include_cloud:
            return None

        response = self._sync_get_cloud_properties(property_key)
        return self._decode_cloud_status_blob(response, property_key)

    def _decode_cloud_status_blob(
        self, response: Any, property_key: str,
    ) -> DreameLawnMowerStatusBlob | None:
        """Decode matching cloud values identically for sync and async callers."""
        for entry in self._normalize_cloud_property_entries(response):
            if str(entry.get("key", "")) == property_key:
                decoded = decode_mower_status_blob(
                    entry.get("value"),
                    source="cloud",
                    property_key=property_key,
                )
                if decoded is not None:
                    return replace(
                        decoded,
                        received_at=_property_entry_received_at(entry),
                    )
        return None

    def _operation_snapshot_from_device(
        self, device: Any, label: str | None,
    ) -> dict[str, Any]:
        snapshot = self._snapshot_from_device(device)
        errors: list[dict[str, str]] = []
        payload: dict[str, Any] = {
            "label": label,
            "captured_at": datetime.now(UTC).isoformat(),
            "snapshot": _operation_snapshot_summary(snapshot),
            "unknown_property_summary": _operation_property_summary(
                getattr(device, "unknown_properties", {}) or {}
            ),
            "realtime_summary": _operation_property_summary(
                getattr(device, "realtime_properties", {}) or {},
                unknown_prefix="UNKNOWN_REALTIME_",
            ),
            "errors": errors,
        }

        return payload

    def _sync_capture_operation_snapshot(
        self,
        label: str | None,
        include_status_blob: bool,
        include_cloud_status_blob: bool,
        include_remote_control: bool,
        include_map_view: bool,
        include_firmware: bool,
        map_timeout: float,
        map_interval: float,
        language: str | None,
    ) -> dict[str, Any]:
        device = self._sync_update_device()
        payload = self._operation_snapshot_from_device(device, label)
        errors = payload["errors"]

        if include_status_blob:
            try:
                status_blob = self._sync_get_status_blob(
                    refresh=False,
                    include_cloud=include_cloud_status_blob,
                )
                payload["status_blob"] = (
                    status_blob.as_dict() if status_blob is not None else None
                )
            except Exception as err:  # noqa: BLE001 - probe snapshots keep evidence
                payload["status_blob"] = None
                errors.append({"section": "status_blob", "error": str(err)})

        if include_remote_control:
            try:
                payload["remote_control_support"] = (
                    self._sync_get_remote_control_support(refresh=False).as_dict()
                )
            except Exception as err:  # noqa: BLE001 - probe snapshots keep evidence
                payload["remote_control_support"] = None
                errors.append({"section": "remote_control_support", "error": str(err)})

        if include_map_view:
            try:
                payload["map_view"] = self._sync_refresh_map_view(
                    timeout=map_timeout,
                    interval=map_interval,
                ).as_dict()
            except Exception as err:  # noqa: BLE001 - probe snapshots keep evidence
                payload["map_view"] = None
                errors.append({"section": "map_view", "error": str(err)})

        if include_firmware:
            try:
                payload["firmware_update"] = self._sync_get_firmware_update_support(
                    refresh=False,
                    include_cloud=True,
                    include_debug_ota_catalog=False,
                    language=language,
                ).as_dict()
            except Exception as err:  # noqa: BLE001 - probe snapshots keep evidence
                payload["firmware_update"] = None
                errors.append({"section": "firmware_update", "error": str(err)})

        return payload

    def _sync_start_zone_mowing(self, zone_ids: Sequence[int]) -> Any:
        """Start mower-native zone mowing for the provided area ids."""
        try:
            response = self._sync_call_app_action(build_zone_mowing_request(zone_ids))
            return ensure_mowing_task_succeeded(response, task_name="zone mowing")
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err
        except MowingTaskResponseError as err:
            error_type = (
                DreameLawnMowerCommandRejectedError
                if isinstance(response, Mapping)
                else DreameLawnMowerConnectionError
            )
            raise error_type(str(err)) from err

    def _sync_start_edge_mowing(self, contour_ids: Sequence[Sequence[int]]) -> Any:
        """Start edge mowing for the provided contour id pairs."""
        try:
            response = self._sync_call_app_action(
                build_edge_mowing_request(contour_ids)
            )
            return ensure_mowing_task_succeeded(response, task_name="edge mowing")
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err
        except MowingTaskResponseError as err:
            error_type = (
                DreameLawnMowerCommandRejectedError
                if isinstance(response, Mapping)
                else DreameLawnMowerConnectionError
            )
            raise error_type(str(err)) from err

    def _sync_start_spot_mowing(self, spot_ids: Sequence[int]) -> Any:
        """Start mower-native spot mowing for the provided saved area ids."""
        try:
            response = self._sync_call_app_action(build_spot_mowing_request(spot_ids))
            return ensure_mowing_task_succeeded(response, task_name="spot mowing")
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err
        except MowingTaskResponseError as err:
            error_type = (
                DreameLawnMowerCommandRejectedError
                if isinstance(response, Mapping)
                else DreameLawnMowerConnectionError
            )
            raise error_type(str(err)) from err

    def _sync_go_to_maintenance_point(self, point_id: int) -> Any:
        """Drive to one mower-configured maintenance point."""
        try:
            response = self._sync_call_app_action(
                build_maintenance_point_request([point_id])
            )
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err
        return client_task_result(response, task_name="maintenance point")

    async def _async_read_device_properties(
        self, device: Any, properties: Sequence[Mapping[str, int | str]], *,
        deadline: float,
    ) -> Any:
        """Read device RPC properties under the existing protocol's ID/lock owner."""
        protocol = device._protocol.cloud

        async def read(cloud: DreameCloudSession) -> Any:
            async with protocol.async_rpc_operation(deadline=deadline) as request_id:
                return await cloud.async_read_device_properties(
                    self._descriptor.did, protocol._host, request_id, properties,
                    deadline=deadline,
                )

        return await self._async_cloud_read(read)

    def _sync_get_batch_device_data(
        self,
        keys: Sequence[str] | None = None,
        *,
        deadline: float | None = None,
    ) -> Mapping[str, Any] | None:
        cloud = (
            self._sync_get_cloud_protocol(deadline=deadline)
            if deadline is not None
            else self._sync_get_cloud_protocol()
        )
        requested = list(keys or [])
        try:
            request_options: dict[str, Any] = {}
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DreameLawnMowerConnectionError(
                        "Batch device-data request timed out."
                    )
                request_options = {
                    "timeout": remaining,
                    "deadline": deadline,
                }
            response = cloud.get_batch_device_datas(requested, **request_options)
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err
        return response if isinstance(response, Mapping) else None

    def _sync_apply_cloud_device_info(
        self, info: dict[str, Any], cancelled: Event, deadline: float,
    ) -> None:
        """Apply native HTTP state under the legacy device's ownership locks."""
        if cancelled.is_set():
            return
        device = self._ensure_device(deadline=deadline, cancelled=cancelled)
        cloud = device._protocol.cloud
        lock = cloud._operation_lock()
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not lock.acquire(timeout=remaining):
            raise DreameLawnMowerConnectionError(
                "Cloud device info timed out waiting for device state."
            )
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._device_ownership_lock.acquire(
                timeout=remaining,
            ):
                raise DreameLawnMowerConnectionError(
                    "Cloud device info timed out waiting for device state."
                )
            try:
                if cancelled.is_set() or self._closing or self._device is not device:
                    return
                if time.monotonic() >= deadline:
                    raise DreameLawnMowerConnectionError(
                        "Cloud device info timed out waiting for device state."
                    )
                cloud._handle_device_info(info)
            finally:
                self._device_ownership_lock.release()
        finally:
            lock.release()

    def _sync_get_cloud_device_info(
        self,
        language: str | None = None,
    ) -> dict[str, Any] | None:
        cloud = self._sync_get_cloud_protocol()

        try:
            if hasattr(cloud, "get_device_info_v2"):
                return cloud.get_device_info_v2(language)
            return cloud.get_device_info()
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err

    async def _async_get_cached_cloud_device_info(self) -> Mapping[str, Any] | None:
        """Refresh cloud presence at a bounded rate and retain last-known state."""
        now = time.monotonic()
        if (
            self._cloud_device_info_refreshed_at > 0
            and now - self._cloud_device_info_refreshed_at
            < _CLOUD_PRESENCE_REFRESH_INTERVAL
        ):
            if self._cloud_device_info_error is not None:
                # Repeated polls retain the failure, without retrying HTTP or
                # growing a traceback chain through cached re-raises.
                raise self._cloud_device_info_error.with_traceback(None)
            return self._latest_cloud_device_info

        try:
            info = await self.async_get_cloud_device_info(language="en")
            if not isinstance(info, Mapping) or not info:
                raise DreameLawnMowerConnectionError(
                    "Cloud device information is unavailable"
                )
        except DreameLawnMowerError as err:
            self._cloud_device_info_error = err
            self._cloud_device_info_refreshed_at = time.monotonic()
            raise
        self._latest_cloud_device_info = dict(info)
        self._cloud_device_info_error = None
        self._cloud_device_info_refreshed_at = time.monotonic()
        return self._latest_cloud_device_info

    def _sync_resume_mowing(self) -> Any:
        """Resume a paused mower task through the app task-control protocol."""
        try:
            response = self._sync_call_app_action(RESUME_MOWING_REQUEST)
            return ensure_mowing_task_succeeded(
                response,
                task_name="resume mowing",
            )
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err
        except MowingTaskResponseError as err:
            error_type = (
                DreameLawnMowerCommandRejectedError
                if isinstance(response, Mapping)
                else DreameLawnMowerConnectionError
            )
            raise error_type(str(err)) from err

    @staticmethod
    def _with_fallback_app_maps(
        map_view: DreameLawnMowerMapView,
        app_view: DreameLawnMowerMapView,
    ) -> DreameLawnMowerMapView:
        if app_view.app_maps is None:
            return map_view
        if map_view.app_maps is None:
            return replace(map_view, app_maps=app_view.app_maps)
        metadata = map_view.app_maps
        object_keys = ("objects", "object_count", "object_error")
        if (
            map_view.source == "app_action_map"
            and type(metadata.get("current_map_index")) is int
            and metadata.get("current_map_index")
            == app_view.app_maps.get("current_map_index")
            and isinstance(metadata.get("inventory_identity"), str)
            and metadata["inventory_identity"]
            == app_view.app_maps.get("inventory_identity")
            and all(metadata.get(key) is None for key in object_keys)
        ):
            # Geometry-only reads omit objects. Retain the primary camera's
            # sanitized result only within the same verified inventory; OBJ
            # lists objects across maps, so a matching current slot is not enough.
            return replace(map_view, app_maps={
                **metadata,
                **{key: app_view.app_maps.get(key) for key in object_keys},
            })
        return map_view

    @staticmethod
    def _with_runtime_position_details(
        map_view: DreameLawnMowerMapView,
        runtime_view: DreameLawnMowerMapView,
    ) -> DreameLawnMowerMapView:
        runtime_details = runtime_view.details
        if not isinstance(runtime_details, Mapping):
            return map_view
        if not any(
            key in runtime_details
            for key in ("runtime_pose_x", "position_status", "docked")
        ):
            return map_view
        details = dict(map_view.details or {})
        for key in (
            "runtime_pose_x",
            "runtime_pose_y",
            "runtime_heading_deg",
            "runtime_region_id",
            "runtime_position_updated_at",
            "position_status",
            "position_source",
            "position_observed_at",
            "docked",
        ):
            value = runtime_details.get(key)
            if value is not None:
                details[key] = value
        return replace(map_view, details=details)

    def _sync_get_cloud_user_features(
        self,
        language: str | None = None,
    ) -> Any:
        cloud = self._sync_get_cloud_protocol()

        try:
            return cloud.get_user_features(language)
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err

    def _sync_get_cloud_device_otc_info(
        self,
        language: str | None = None,
    ) -> Any:
        cloud = self._sync_get_cloud_protocol()

        try:
            if hasattr(cloud, "get_device_otc_info"):
                return cloud.get_device_otc_info(language)
            return None
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err

    def _sync_get_cloud_firmware_check(
        self,
        language: str | None = None,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        cloud = self._sync_get_cloud_protocol()

        try:
            raw = cloud.check_device_version(language)
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err

        result = _normalize_cloud_firmware_check(
            raw,
            current_version=_as_optional_text(
                getattr(
                    getattr(self._ensure_device(), "info", None),
                    "firmware_version",
                    None,
                )
            ),
        )
        if include_raw:
            result["raw"] = _json_safe(raw, max_depth=4)
        return result

    def _sync_approve_firmware_update(
        self,
        language: str | None = None,
    ) -> dict[str, Any]:
        cloud = self._sync_get_cloud_protocol()

        try:
            raw = cloud.manual_firmware_update(language)
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err

        return firmware_approval_result(raw)

    def _sync_get_app_plugin_version(
        self,
        app_version_code: int = 2050300,
        os: int = 1,
    ) -> Any:
        cloud = self._sync_get_cloud_protocol()
        try:
            if hasattr(cloud, "get_app_plugin_version"):
                return cloud.get_app_plugin_version(
                    self._descriptor.model,
                    app_version_code,
                    os,
                )
            return None
        except DeviceException as err:
            raise DreameLawnMowerConnectionError(str(err)) from err
