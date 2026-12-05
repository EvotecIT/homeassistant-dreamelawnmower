"""Native startup HTTP with owned MQTT and legacy device initialization."""

from __future__ import annotations

import asyncio
import time
from threading import Event
from typing import TYPE_CHECKING

from .client_presence import require_online_startup
from .device_privacy import AI_POLICY_PROPERTY, decode_ai_policy_acceptance
from .device_property_read import (
    apply_device_property_response_plan,
    build_device_property_request,
)
from .exceptions import DreameLawnMowerConnectionError

if TYPE_CHECKING:
    from .client import DreameLawnMowerClient
    from .cloud_session import DreameCloudSession
    from .device import DreameMowerDevice


async def async_start_device(
    client: DreameLawnMowerClient, device: DreameMowerDevice,
    cloud: DreameCloudSession, *, deadline: float, cancelled: Event,
) -> None:
    """Reuse native login and metadata before starting the existing MQTT owner."""
    from .client_device_actions import async_run_device_plan
    from .client_map_frames import NativeMissingMapFrames
    from .client_map_maintenance import NativeMapLists
    from .client_map_poll import NativeMapPolling
    from .client_mqtt_auth import NativeMqttAuthentication
    from .client_mqtt_connection import NativeMqttConnection
    from .client_mqtt_messages import NativeMqttMessages
    from .client_refresh import _run_state_worker

    mqtt_protocol = device._protocol.cloud
    if mqtt_protocol._native_mqtt_connection is None:
        if client._native_mqtt_connection is not None:
            await client._native_mqtt_connection.async_close()
        client._native_mqtt_connection = NativeMqttConnection(client)
        mqtt_protocol._native_mqtt_connection = client._native_mqtt_connection
    if device._native_message_receiver is None:
        message_owner = NativeMqttMessages(client, device)
        device._native_message_receiver = message_owner.request
        device._native_connected_receiver = message_owner.request_connected
        device._native_drive_telemetry_pending = message_owner.drive_telemetry_pending
    manager = device._map_manager
    if manager is not None and manager._native_update_request is None:
        manager._native_update_request = NativeMapPolling(client, device).request
    if manager is not None and manager._native_list_request is None:
        manager._native_list_request = NativeMapLists(client, device).request
    if manager is not None and manager._native_missing_frame_request is None:
        manager._native_missing_frame_request = NativeMissingMapFrames(
            client, device
        ).request
    if mqtt_protocol._native_authentication_request is None:
        mqtt_protocol._native_authentication_request = NativeMqttAuthentication(
            client, device, mqtt_protocol,
        ).request

    def ensure_active() -> None:
        if cancelled.is_set() or client._closing or client._device is not device:
            raise DreameLawnMowerConnectionError("Device startup was cancelled")
        if time.monotonic() >= deadline:
            raise DreameLawnMowerConnectionError("Device startup timed out")

    try:
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            ensure_active()
            info = await cloud.async_get_connection_info(
                client._descriptor.did, deadline=deadline,
            )
            if not info:
                raise DreameLawnMowerConnectionError(
                    "Cloud device information is unavailable"
                )
            ensure_active()
            require_online_startup(client, info)
            authentication = cloud.authentication

            def initialize() -> None:
                protocol = device._protocol.cloud
                lock = protocol._operation_lock()
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not lock.acquire(timeout=remaining):
                    raise DreameLawnMowerConnectionError(
                        "Device startup timed out waiting for connection ownership"
                    )
                try:
                    ensure_active()
                    protocol._handle_device_info(info)
                    protocol._apply_authentication(authentication)
                    connected_info = protocol._connect_device_info_unlocked(
                        info, device._message_callback, device._connected_callback,
                        nonblocking=True,
                    )
                    if connected_info is None:
                        raise DreameLawnMowerConnectionError(
                            "Device connection ended during startup"
                        )
                    device._protocol._connected = True
                    device.token, device.host = " ", protocol._host
                    if device.two_factor_url:
                        device.two_factor_url = None
                        device._property_changed()
                    ensure_active()
                    device._prepare_device_initialization(connected_info)
                finally:
                    lock.release()

            await _run_state_worker(initialize, cancelled)
            ensure_active()
            protocol = device._protocol.cloud
            requests = build_device_property_request(
                device._default_properties, device.property_mapping, device.data,
                ready=device._ready, require_fresh_state=False,
            )
            async with protocol.async_rpc_operation(deadline=deadline) as request_id:
                results = await cloud.async_read_device_properties(
                    client._descriptor.did, protocol._host,
                    request_id, requests, deadline=deadline,
                )

            if not isinstance(results, (list, tuple)) or not results:
                raise DreameLawnMowerConnectionError(
                    "Initial device properties are unavailable"
                )

            privacy_response = None
            try:
                privacy_response = await cloud.async_get_batch_device_datas(
                    client._descriptor.did, [AI_POLICY_PROPERTY], deadline=deadline,
                )
            except DreameLawnMowerConnectionError:
                # Optional metadata must not block a usable device, but the
                # shared deadline and cancellation still govern this startup.
                ensure_active()
            accepted = decode_ai_policy_acceptance(privacy_response)

            def require_current(current: DreameMowerDevice) -> None:
                ensure_active()
                if current is not device:
                    raise DreameLawnMowerConnectionError(
                        "Device changed during startup"
                    )

            try:
                await async_run_device_plan(
                    client,
                    lambda current: apply_device_property_response_plan(
                        current, results, require_fresh_state=False,
                    ),
                    deadline=deadline, require_device=require_current,
                )
            except Exception as err:
                raise DreameLawnMowerConnectionError(
                    "Initial device properties are invalid"
                ) from err

            def finish() -> None:
                lock = protocol._operation_lock()
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not lock.acquire(timeout=remaining):
                    raise DreameLawnMowerConnectionError(
                        "Device startup timed out waiting to apply properties"
                    )
                try:
                    ensure_active()
                    if accepted is not None:
                        device.status.ai_policy_accepted = accepted
                    # Map maintenance still owns legacy callbacks. Keep them
                    # tracked until they finish on shutdown.
                    device._finish_device_initialization(refresh_privacy=False)
                    ensure_active()
                finally:
                    lock.release()

            await _run_state_worker(finish, cancelled)
            ensure_active()
    except TimeoutError as err:
        raise DreameLawnMowerConnectionError("Device startup timed out") from err
