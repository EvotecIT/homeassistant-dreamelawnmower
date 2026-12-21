"""Ordered device-message delivery from the MQTT thread to the client loop."""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from collections import deque
from collections.abc import Callable, Generator
from threading import Lock
from typing import TYPE_CHECKING, Any

from .client_device_actions import async_run_device_plan
from .client_state_reads import async_read_device_state
from .device_action_plan import DevicePlanEffect
from .device_property_read import DRIVE_SAFETY_PROPERTIES
from .exceptions import DreameLawnMowerConnectionError

if TYPE_CHECKING:
    from .client import DreameLawnMowerClient
    from .device import DreameMowerDevice

_LOGGER = logging.getLogger(__name__)


class NativeMqttMessages:
    """Serialize messages and keep their state/network work owned through close."""

    def __init__(
        self, client: DreameLawnMowerClient, device: DreameMowerDevice
    ) -> None:
        self._client, self._device = client, device
        self._protocol = device._protocol.cloud
        self._loop = asyncio.get_running_loop()
        self._messages: deque[
            tuple[int, dict[str, Any] | None, float | None, bool]
        ] = deque()
        self._generation = device._mqtt_generation
        self._task: asyncio.Task[None] | None = None
        self._drive_telemetry_lock = Lock()
        self._pending_drive_telemetry = 0
        self._drive_property_keys = ((1, 1),) + tuple(
            (mapping["siid"], mapping["piid"])
            for prop, mapping in device.property_mapping.items()
            if prop in DRIVE_SAFETY_PROPERTIES
        )

    def drive_telemetry_pending(self) -> bool:
        """Check safety updates on the event loop without waiting for callbacks."""
        with self._drive_telemetry_lock:
            return self._pending_drive_telemetry != 0

    def _discard(self, drive_telemetry: bool) -> None:
        if drive_telemetry:
            with self._drive_telemetry_lock:
                self._pending_drive_telemetry -= 1

    def _is_drive_telemetry(self, message: dict[str, Any] | None) -> bool:
        if message is None:
            return True  # A reconnect invalidates the previous connection's evidence.
        params = message.get("params")
        return (
            message.get("method") == "properties_changed"
            and isinstance(params, list)
            and any(
                isinstance(param, dict)
                and (param.get("siid"), param.get("piid")) in self._drive_property_keys
                for param in params
            )
        )

    def _active(self) -> bool:
        return (
            not self._client._closing
            and self._client._device is self._device
            and self._device._protocol.cloud is self._protocol
            and not self._protocol._shutdown_requested
        )

    def request(self, message: dict[str, Any]) -> None:
        """Detach a Paho payload without waiting for worker-owned device state."""
        if not self._active() or not self._device._ready or self._loop.is_closed():
            return
        self._schedule(message, time.monotonic())

    def request_connected(self) -> None:
        """Order reconnect before subsequent Paho messages without taking a lock."""
        if self._active() and not self._loop.is_closed():
            self._schedule(None, None)

    def _schedule(
        self, message: dict[str, Any] | None, received_at: float | None,
    ) -> None:
        drive_telemetry = self._is_drive_telemetry(message)
        if drive_telemetry:
            with self._drive_telemetry_lock:
                self._pending_drive_telemetry += 1
        try:
            snapshot = copy.deepcopy(message)
            self._dispatch(
                lambda: self._enqueue(snapshot, received_at, drive_telemetry)
            )
        except BaseException as error:
            self._discard(drive_telemetry)
            if not isinstance(error, RuntimeError) or not self._loop.is_closed():
                raise

    def _dispatch(self, callback: Callable[[], None]) -> None:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is self._loop:
            callback()
        else:
            self._loop.call_soon_threadsafe(callback)

    def _enqueue(
        self,
        message: dict[str, Any] | None,
        received_at: float | None,
        drive_telemetry: bool,
    ) -> None:
        if not self._active():
            self._discard(drive_telemetry)
            return
        if message is None:
            self._generation += 1
        self._messages.append((self._generation, message, received_at, drive_telemetry))
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._consume())
            self._client._cloud_read_tasks.add(self._task)
            self._task.add_done_callback(self._completed)

    def _require_device(self, device: DreameMowerDevice, generation: int) -> None:
        if (
            device is not self._device
            or not self._active()
            or generation != self._generation
            or device._mqtt_generation != generation
        ):
            raise DreameLawnMowerConnectionError("MQTT message owner changed")

    async def _consume(self) -> None:
        try:
            while self._messages and self._active():
                generation, message, received_at, drive_telemetry = (
                    self._messages.popleft()
                )
                try:
                    if message is not None and generation != self._generation:
                        continue
                    if message is None or self._device._mqtt_generation != generation:

                        def connected(
                            device: DreameMowerDevice,
                            current_generation: int = generation,
                        ) -> None:
                            if device is not self._device or not self._active():
                                raise DreameLawnMowerConnectionError(
                                    "MQTT connection owner changed"
                                )
                            device._apply_connected_callback(current_generation)

                        await async_read_device_state(
                            self._client, connected, refresh=False
                        )
                        if message is None:
                            continue

                    def message_plan(
                        device: DreameMowerDevice,
                        current_message: dict[str, Any] = message,
                        message_received_at: float | None = received_at,
                    ) -> Generator[DevicePlanEffect, Any]:
                        owner = getattr(
                            self._protocol, "_native_mqtt_connection", None,
                        )

                        def record_state() -> None:
                            # Report acceptance before map I/O can fail or a poll
                            # can replace the cached heartbeat.
                            if owner is not None and message_received_at is not None:
                                owner.received(
                                    received_at=message_received_at, state=True,
                                )

                        if owner is not None and message_received_at is not None:
                            owner.received(received_at=message_received_at, state=False)
                        return device._message_plan(
                            current_message,
                            mqtt_received_monotonic=message_received_at,
                            on_state=record_state,
                        )

                    def require_device(
                        device: DreameMowerDevice,
                        current_generation: int = generation,
                    ) -> None:
                        self._require_device(device, current_generation)

                    await async_run_device_plan(
                        self._client,
                        message_plan,
                        require_device=require_device,
                    )
                except Exception as error:
                    _LOGGER.warning(
                        "MQTT message application failed (%s)", type(error).__name__
                    )
                finally:
                    self._discard(drive_telemetry)
        finally:
            # Shutdown or owner replacement invalidates the queued messages too.
            while self._messages:
                _, _, _, drive_telemetry = self._messages.popleft()
                self._discard(drive_telemetry)

    def _completed(self, task: asyncio.Task[None]) -> None:
        self._client._cloud_read_tasks.discard(task)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                _LOGGER.warning("MQTT message worker failed (%s)", type(error).__name__)
