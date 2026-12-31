"""Native polling with owned legacy state callbacks during the transport migration."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable, Generator
from threading import Event, Lock
from typing import TYPE_CHECKING, Any

from .app_protocol import MOWER_RAW_STATUS_PROPERTY_KEY
from .client_startup import async_start_device
from .device_action_plan import DevicePlanEffect
from .device_property_read import (
    apply_device_property_response_plan,
    build_device_property_request,
    cache_polled_heartbeat,
    project_drive_state,
    record_response_heartbeat,
)
from .device_types import DreameMowerProperty
from .exceptions import (
    DeviceException,
    DeviceUpdateFailedException,
    DreameLawnMowerConnectionError,
    RemoteControlStateEvidenceError,
    VideoStateEvidenceError,
)

_SILENT_STATE_POLL_SECONDS = 60
_STATE_PROPERTIES = (
    DreameMowerProperty.STATE,
    DreameMowerProperty.ERROR,
    DreameMowerProperty.BATTERY_LEVEL,
    DreameMowerProperty.CHARGING_STATUS,
    DreameMowerProperty.STATUS,
    DreameMowerProperty.TASK_STATUS,
    DreameMowerProperty.CLEANING_PAUSED,
)


if TYPE_CHECKING:
    from .client import DreameLawnMowerClient
    from .client_cleanup import OwnedCleanup
    from .cloud_session import DreameCloudSession
    from .device import DreameMowerDevice
    from .device_property_read import LidaxRemoteControlRead, LidaxVideoStateRead


async def _run_state_worker[T](operation: Callable[[], T], cancelled: Event) -> T:
    """Keep an already-started callback owned until it finishes on cancellation."""
    start_lock = Lock()
    started = False

    def run() -> T:
        nonlocal started
        with start_lock:
            if cancelled.is_set():
                raise asyncio.CancelledError
            started = True
        return operation()

    worker = asyncio.create_task(asyncio.to_thread(run))
    interrupted = False
    while not worker.done():
        try:
            # Waiting does not cancel the worker or create a shield future
            # that reports its expected cancellation failure independently.
            # This owner retrieves the result after the worker has drained.
            await asyncio.wait({worker})
        except asyncio.CancelledError:
            with start_lock:
                cancelled.set()
                if not started:
                    # A queued operation can be cancelled without waiting for
                    # an unrelated occupied executor. The gate also prevents
                    # its body starting if the executor races cancellation.
                    worker.cancel()
            interrupted = True
    if interrupted:
        # Retrieve any worker failure while preserving the caller's cancellation.
        if not worker.cancelled():
            worker.exception()
        raise asyncio.CancelledError
    return worker.result()


async def async_update_device(
    client: DreameLawnMowerClient,
    *,
    force_request_properties: bool = False,
    deadline: float | None = None,
    _cleanup: OwnedCleanup | None = None,
    video_read: LidaxVideoStateRead | None = None,
    remote_read: LidaxRemoteControlRead | None = None,
    drive_preview: bool = False,
) -> DreameMowerDevice:
    """Use native startup metadata and RPC with owned legacy state callbacks."""
    if _cleanup is not None:
        _cleanup.require_active(client)
        deadline = min(deadline, _cleanup.deadline) if deadline else _cleanup.deadline
    cancelled = Event()
    supplied_deadline = deadline
    if deadline is not None and not math.isfinite(deadline):
        raise ValueError("Device refresh deadline must be finite")
    if force_request_properties and deadline is None:
        deadline = time.monotonic() + 20

    def ensure_active() -> None:
        if _cleanup is not None:
            _cleanup.require_active(client)
        if cancelled.is_set() or (_cleanup is None and client._closing):
            raise DreameLawnMowerConnectionError("Device refresh was cancelled")
        if deadline is not None and time.monotonic() >= deadline:
            raise DreameLawnMowerConnectionError("Device refresh timed out")

    def prepare() -> tuple[DreameMowerDevice, list[DreameMowerProperty] | None]:
        ensure_active()
        if drive_preview:
            existing = client._device
            if (existing is None or not existing._ready or existing._update_running
                    or not existing._protocol.cloud._host):
                raise RemoteControlStateEvidenceError(
                    "Wait for a current mower connection before checking manual drive."
                )
            return existing, list(_STATE_PROPERTIES)
        device = (
            _cleanup.device
            if _cleanup is not None
            else client._ensure_device(deadline=deadline, cancelled=cancelled)
        )
        if device._update_running:
            if force_request_properties:
                raise DeviceUpdateFailedException(
                    "Fresh mower task state is unavailable "
                    "while another update is running."
                )
            return device, None
        if _cleanup is None and (
            not device._ready
            or (supplied_deadline is None and not device.cloud_connected)
        ):
            return device, []
        return device, select_properties(device)

    poll_generation: int | None = None
    poll_entries: dict[str, Any] = {}

    def select_properties(device: DreameMowerDevice) -> list[DreameMowerProperty]:
        nonlocal poll_generation
        ensure_active()
        properties = device._select_update_properties()
        if (
            force_request_properties
            or not device._protocol.dreame_cloud
            or not device.device_connected
        ):
            return properties
        if device.status.map_backup_status:
            return [DreameMowerProperty.MAP_BACKUP_STATUS]
        if device.status.map_recovery_status:
            return [DreameMowerProperty.MAP_RECOVERY_STATUS]
        # A broker connection alone does not establish a working subscription.
        # Limit attempts even when the mower fails to answer the read.
        now = time.monotonic()
        if (
            _cleanup is None
            and now - device._last_state_refresh >= _SILENT_STATE_POLL_SECONDS
        ):
            device._last_state_refresh = now
            if (owner := getattr(client, "_native_mqtt_connection", None)) is not None:
                owner.fallback_reads += 1
            poll_generation = device._mqtt_generation
            keys = {MOWER_RAW_STATUS_PROPERTY_KEY}
            for prop in _STATE_PROPERTIES:
                mapping = device.property_mapping.get(prop)
                if mapping:
                    keys.add(f"{mapping['siid']}.{mapping['piid']}")
            poll_entries.update(
                (key, device.realtime_properties.get(key)) for key in keys
            )
            return list(_STATE_PROPERTIES)
        return []

    def poll_superseded(current: DreameMowerDevice) -> bool:
        """Ignore only fallback samples overtaken by a reconnect or state update."""
        if poll_generation is None:
            return False
        # The receiver marks reconnects and state messages pending before
        # the consumer advances the device generation or applies properties.
        pending = current._native_drive_telemetry_pending
        return (
            (pending is not None and pending())
            or current._mqtt_generation != poll_generation
            or any(
                current.realtime_properties.get(key) is not entry
                for key, entry in poll_entries.items()
            )
        )

    async def refresh(cloud: DreameCloudSession) -> DreameMowerDevice:
        async with client._refresh_lock:
            try:
                device, properties = await _run_state_worker(prepare, cancelled)
                ensure_active()
                if properties is None:
                    return device
                rpc_deadline = (
                    deadline if deadline is not None else time.monotonic() + 20
                )
                if not drive_preview and _cleanup is None and (
                    not device._ready
                    or (supplied_deadline is None and not device.cloud_connected)
                ):
                    await async_start_device(
                        client,
                        device,
                        cloud,
                        deadline=rpc_deadline,
                        cancelled=cancelled,
                    )
                    properties = await _run_state_worker(
                        lambda: select_properties(device),
                        cancelled,
                    )
                protocol = device._protocol.cloud
                results: object = None
                requested_monotonic = received_monotonic = 0.0
                read_generation = getattr(device, "_mqtt_generation", 0)
                if properties:
                    requests = build_device_property_request(
                        properties,
                        device.property_mapping,
                        device.data,
                        # Startup can succeed with partial data. Probe the entire
                        # fallback set even if a property has never been cached.
                        ready=(
                            device._ready and poll_generation is None
                            and not drive_preview
                        ),
                        require_fresh_state=force_request_properties
                        or poll_generation is not None,
                        remote_control_read=remote_read is not None,
                    )
                    if requests:
                        async with protocol.async_rpc_operation(
                            deadline=rpc_deadline,
                        ) as request_id:
                            evidence_read = video_read or remote_read
                            if evidence_read is not None:
                                evidence_read.begin(device)
                            requested_monotonic = time.monotonic()
                            read_generation = getattr(device, "_mqtt_generation", 0)
                            results = await cloud.async_read_device_properties(
                                client._descriptor.did,
                                protocol._host,
                                request_id,
                                requests,
                                deadline=rpc_deadline,
                                strict_response=remote_read is not None,
                            )

                        if (
                            remote_read is not None
                            and isinstance(results, list | tuple)
                            and remote_read.needs_fault_read(results)
                            and remote_read.heartbeat_codes(device, results) is None
                        ):
                            # Keep the original telemetry window and deadline. Only
                            # the missing read can be repeated, never the drive command.
                            ensure_active()
                            fault = DreameMowerProperty.ERROR
                            query: dict[str, int | str] = {
                                "did": str(fault.value),
                                **device.property_mapping[fault],
                            }
                            async with protocol.async_rpc_operation(
                                deadline=rpc_deadline,
                            ) as fault_id:
                                reply = await cloud.async_read_device_properties(
                                    client._descriptor.did, protocol._host, fault_id,
                                    [query],
                                    deadline=rpc_deadline,
                                    strict_response=True,
                                )
                            results = remote_read.with_fault_reply(
                                device, results, reply,
                            )

                    received_monotonic = time.monotonic()

                if drive_preview:
                    # Do not enter the normal update plan. State transitions
                    # there can stop a task or restore previous settings.
                    def preview() -> DreameMowerDevice:
                        while not device._state_lock.acquire(timeout=0.05):
                            ensure_active()
                        try:
                            ensure_active()
                            if client._device is not device:
                                raise RemoteControlStateEvidenceError(
                                    "Mower changed during the safety check."
                                )
                            return project_drive_state(device, results, remote_read)
                        finally:
                            device._state_lock.release()

                    return await _run_state_worker(preview, cancelled)

                from .client_device_actions import async_run_device_plan

                def require_current(current: DreameMowerDevice) -> None:
                    ensure_active()
                    if current is not device:
                        raise DreameLawnMowerConnectionError(
                            "Device changed during refresh"
                        )

                def apply(
                    current: DreameMowerDevice,
                ) -> Generator[DevicePlanEffect, Any]:
                    if properties and not poll_superseded(current):
                        if video_read is not None:
                            video_read.require_same_connection(current)
                        fault_was_cleared = current._cached_fault_cleared()
                        if getattr(current, "_mqtt_generation", 0) == read_generation:
                            record_response_heartbeat(
                                current, results, requested_monotonic,
                            )
                        try:
                            if poll_generation is not None:
                                cache_polled_heartbeat(current, results)
                            yield from apply_device_property_response_plan(
                                current,
                                results,
                                require_fresh_state=force_request_properties,
                                video_read=video_read,
                                remote_read=remote_read,
                                requested_monotonic=requested_monotonic,
                                read_generation=read_generation,
                                received_monotonic=received_monotonic,
                            )
                        except (
                            RemoteControlStateEvidenceError, VideoStateEvidenceError,
                        ):
                            raise
                        except Exception as err:
                            raise DeviceUpdateFailedException(err) from None
                        finally:
                            # The verdict stays valid when a drive is refused.
                            if current._cached_fault_cleared() != fault_was_cleared:
                                current._property_changed()
                    yield from current._finish_update_plan()

                await async_run_device_plan(
                    client,
                    apply,
                    deadline=rpc_deadline,
                    _cleanup=_cleanup,
                    require_device=require_current,
                )
                ensure_active()
                return device
            except DeviceException as err:
                raise DreameLawnMowerConnectionError(str(err)) from err
            finally:
                cancelled.set()

    async def bounded_refresh(cloud: DreameCloudSession) -> DreameMowerDevice:
        try:
            async with asyncio.timeout(
                None if deadline is None else max(0, deadline - time.monotonic())
            ):
                return await refresh(cloud)
        except TimeoutError as err:
            raise DreameLawnMowerConnectionError("Device refresh timed out") from err

    if _cleanup is not None:
        return await bounded_refresh(_cleanup.cloud)
    return await client._async_cloud_read(bounded_refresh)
