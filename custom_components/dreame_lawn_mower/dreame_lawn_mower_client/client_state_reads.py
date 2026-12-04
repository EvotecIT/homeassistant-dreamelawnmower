"""Owned state-only reads with native refresh and optional cloud fallback."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from threading import Event
from typing import TYPE_CHECKING, Any

from .app_protocol import MOWER_RAW_STATUS_PROPERTY_KEY
from .client_refresh import _run_state_worker
from .device_property_read import (
    build_device_property_request,
    docked_idle_heartbeat_from_poll,
)
from .device_types import DreameMowerProperty
from .exceptions import DreameLawnMowerConnectionError, DreameLawnMowerError
from .runtime_state import needs_docked_task_evidence

if TYPE_CHECKING:
    from .client import DreameLawnMowerClient
    from .cloud_session import DreameCloudSession
    from .device import DreameMowerDevice
    from .models import DreameLawnMowerSnapshot, DreameLawnMowerStatusBlob


_DOCKED_TASK_POLL_TIMEOUT_SECONDS = 3.0
_DOCKED_TASK_SNAPSHOT_TIMEOUT_SECONDS = 1.0


def read_locked_device_state[T](
    device: DreameMowerDevice,
    read_state: Callable[[DreameMowerDevice], T],
    require_active: Callable[[], None],
) -> T:
    """Acquire state with bounded waits and recheck lifetime around callbacks."""
    while True:
        require_active()
        if device._state_lock.acquire(timeout=0.05):
            break
    try:
        require_active()
        device._plan_cleanup.drain()
        require_active()
        result = read_state(device)
        require_active()
        return result
    finally:
        device._state_lock.release()


async def async_read_device_state[T](
    client: DreameLawnMowerClient,
    read_state: Callable[[DreameMowerDevice], T],
    *, refresh: bool, deadline: float | None = None,
) -> T:
    """Refresh natively, then drain any started state reader before closing."""
    cancelled = Event()
    read_deadline = time.monotonic() + 20.0
    if deadline is not None:
        if not math.isfinite(deadline):
            raise ValueError("Device state read deadline must be finite")
        read_deadline = min(read_deadline, deadline)

    async def read(_cloud: DreameCloudSession) -> T:
        if refresh:
            device = (
                await client._async_update_device()
                if deadline is None
                else await client._async_update_device(deadline=read_deadline)
            )
        else:
            device = await _run_state_worker(
                lambda: client._ensure_device(
                    deadline=read_deadline, cancelled=cancelled,
                ),
                cancelled,
            )

        def active() -> None:
            if cancelled.is_set() or client._closing or client._device is not device:
                raise DreameLawnMowerConnectionError("Device state read was cancelled")
            if time.monotonic() >= read_deadline:
                raise DreameLawnMowerConnectionError("Device state read timed out")

        def build() -> T:
            return read_locked_device_state(device, read_state, active)

        return await _run_state_worker(build, cancelled)

    async def bounded(cloud: DreameCloudSession) -> T:
        try:
            async with asyncio.timeout(max(0, read_deadline - time.monotonic())):
                return await read(cloud)
        except TimeoutError as error:
            raise DreameLawnMowerConnectionError(
                "Device state read timed out"
            ) from error
        finally:
            cancelled.set()

    return await client._async_cloud_read(bounded)


async def async_read_cached_property[T](
    client: DreameLawnMowerClient,
    property_key: str,
    read_state: Callable[[DreameMowerDevice], T | None],
    decode_cloud: Callable[[Any], T | None],
    *, refresh: bool, include_cloud: bool,
) -> T | None:
    """Keep realtime evidence first and own the complete cloud fallback."""
    async def read(_cloud: DreameCloudSession) -> T | None:
        value = await async_read_device_state(client, read_state, refresh=refresh)
        if value is not None or not include_cloud:
            return value
        response = await client.async_get_cloud_properties(property_key)
        return decode_cloud(response)

    return await client._async_cloud_read(read)


async def async_poll_docked_task_state(
    client: DreameLawnMowerClient,
    device: DreameMowerDevice,
    snapshot: DreameLawnMowerSnapshot,
) -> DreameLawnMowerSnapshot:
    """Recover missing standby evidence through a bounded, read-only RPC."""
    deadline = time.monotonic() + _DOCKED_TASK_POLL_TIMEOUT_SECONDS
    generation = device._mqtt_generation
    realtime_heartbeat = device.realtime_properties.get(MOWER_RAW_STATUS_PROPERTY_KEY)
    requests = build_device_property_request(
        [DreameMowerProperty.STATE], device.property_mapping, device.data,
        ready=device._ready, require_fresh_state=True,
    )
    protocol = device._protocol.cloud

    async def read(cloud: DreameCloudSession) -> DreameLawnMowerStatusBlob | None:
        async with protocol.async_rpc_operation(deadline=deadline) as request_id:
            requested_at = time.time()
            results = await cloud.async_read_device_properties(
                client.descriptor.did, protocol._host, request_id, requests,
                deadline=deadline,
            )
        return docked_idle_heartbeat_from_poll(
            results, model=client.descriptor.model, requested_at=requested_at,
        )

    try:
        async with asyncio.timeout(_DOCKED_TASK_POLL_TIMEOUT_SECONDS):
            heartbeat = await client._async_cloud_read(read)
    except (DreameLawnMowerError, TimeoutError):
        heartbeat = None

    def merge(current: DreameMowerDevice) -> DreameLawnMowerSnapshot:
        updated = client._display_snapshot_from_device(current)
        if (
            heartbeat is not None
            and current is device
            and generation == current._mqtt_generation
            and realtime_heartbeat is current.realtime_properties.get(
                MOWER_RAW_STATUS_PROPERTY_KEY
            )
            and needs_docked_task_evidence(updated)
            and not current.status.running
        ):
            client._polled_docked_heartbeat = (
                current, generation, realtime_heartbeat, heartbeat,
            )
            return client._display_snapshot_from_device(current)
        return updated

    # Even an inconclusive poll can overlap a new realtime update.
    try:
        return await async_read_device_state(
            client, merge, refresh=False,
            deadline=time.monotonic() + _DOCKED_TASK_SNAPSHOT_TIMEOUT_SECONDS,
        )
    except DreameLawnMowerConnectionError:
        return snapshot
