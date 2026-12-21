"""Own the HA-facing MQTT connection and reconnect task."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import paho.mqtt.client as mqtt

from .mqtt_event_loop import MqttEventLoop

if TYPE_CHECKING:
    from .client import DreameLawnMowerClient

_LOGGER = logging.getLogger(__name__)
MQTT_CONNECT_TIMEOUT = 20.0
MQTT_SILENCE_SECONDS = 600.0
MQTT_RECOVERY_SECONDS = 60.0
MQTT_ACK_SECONDS = 20.0


class NativeMqttConnection:
    """Keep connection retries and cleanup on the owning asyncio loop."""

    def __init__(self, owner: DreameLawnMowerClient) -> None:
        self._owner = owner
        self._loop = asyncio.get_running_loop()
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self._topic: str | None = None
        self._mid: int | None = None
        self._refresh_on_ack = False
        self._subscription = "disconnected"
        self._subscribed_at = 0.0
        self._last_state = 0.0
        self._last_message_at: str | None = None
        self._last_state_at: str | None = None
        self._resubscriptions = 0
        self._connections = 0
        self.fallback_reads = 0
        self._recovery_reason: str | None = None

    def diagnostics(self) -> dict[str, Any]:
        region = getattr(self._owner, "_country", None)
        return {
            "region": (
                region if isinstance(region, str)
                and region.isalpha() and len(region) <= 3 else None
            ),
            "subscription": self._subscription,
            "last_message_at": self._last_message_at,
            "last_state_at": self._last_state_at,
            "reconnects": max(0, self._connections - 1),
            "resubscriptions": self._resubscriptions,
            "fallback_reads": self.fallback_reads,
            "last_recovery_reason": self._recovery_reason,
        }

    def received(self, *, state: bool, received_at: float) -> None:
        # Application can lag behind socket receipt. Only traffic received
        # after the current subscription can establish its liveness.
        if received_at < self._subscribed_at:
            return
        age = max(0.0, time.monotonic() - received_at)
        receipt = datetime.fromtimestamp(time.time() - age, UTC)
        self._last_message_at = receipt.isoformat()
        if state and received_at >= self._last_state:
            self._last_state = received_at
            self._last_state_at = self._last_message_at

    def subscribe(self, client: mqtt.Client, topic: str) -> None:
        self._topic = topic
        self._subscribed_at = time.monotonic()
        code, self._mid = client.subscribe(topic)
        self._subscription = "pending" if code == mqtt.MQTT_ERR_SUCCESS else "failed"

    async def _monitor(self, client: mqtt.Client, disconnected: asyncio.Event) -> None:
        # Only state pushes reset silence. Polls and unrelated map messages can
        # keep arriving while the broker no longer forwards mower state.
        recovery_at: float | None = None
        while not disconnected.is_set() and not self._closed:
            now = time.monotonic()
            if self._subscription in {"failed", "refused"}:
                self._recovery_reason = self._subscription
                return
            if recovery_at is not None and self._last_state > recovery_at:
                recovery_at = None
            if self._subscription == "pending":
                remaining = self._subscribed_at + MQTT_ACK_SECONDS - now
                if remaining <= 0:
                    self._recovery_reason = "ack_timeout"
                    return
            elif recovery_at is not None:
                remaining = recovery_at + MQTT_RECOVERY_SECONDS - now
                if remaining <= 0:
                    self._recovery_reason = "silent_after_resubscribe"
                    return
            else:
                remaining = self._last_state + MQTT_SILENCE_SECONDS - now
                if remaining <= 0:
                    if self._topic is None:
                        self._recovery_reason = "silent"
                        return
                    self._resubscriptions += 1
                    self._recovery_reason = "silent"
                    recovery_at = now
                    self._refresh_on_ack = True
                    self.subscribe(client, self._topic)
                    continue
            try:
                await asyncio.wait_for(disconnected.wait(), remaining)
            except TimeoutError:
                continue

    def request(self, client: mqtt.Client, host: str, port: int) -> None:
        """Accept startup from the serialized device worker."""
        self._loop.call_soon_threadsafe(self._start, client, host, port)

    def _start(self, client: mqtt.Client, host: str, port: int) -> None:
        if self._closed or self._owner._closing:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(client, host, port))
            self._task.add_done_callback(self._completed)

    def _completed(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOGGER.warning("MQTT connection owner failed (%s)", type(error).__name__)

    async def _run(self, client: mqtt.Client, host: str, port: int) -> None:
        original_subscribe = client.on_subscribe
        original_connect = client.on_connect

        def on_subscribe(*args: Any) -> None:
            if args[2] == self._mid:
                granted = args[3]
                if not granted or any(q not in (0, 1, 2) for q in granted):
                    self._subscription = "refused"
                    _LOGGER.warning("MQTT broker refused the mower subscription")
                    disconnected.set()
                    self._recovery_reason = "refused"
                else:
                    self._subscription = "acknowledged"
                    if self._refresh_on_ack:
                        self._refresh_on_ack = False
                        device = self._owner._device
                        if device is not None and not self._closed:
                            device.schedule_update(0, True)
            if original_subscribe is not None:
                original_subscribe(*args)

        original_disconnect = client.on_disconnect
        disconnected = asyncio.Event()
        acknowledged = asyncio.Event()
        accepted = False

        def on_connect(*args: Any) -> None:
            nonlocal accepted
            accepted = args[3] == 0
            if accepted:
                self._connections += 1
                self._last_state = time.monotonic()
                self._refresh_on_ack = False
                self._topic = None
                self._mid = None
                self._subscription = "connected"
            acknowledged.set()
            if original_connect is not None:
                original_connect(*args)
            if args[3] != 0:
                disconnected.set()

        def on_disconnect(*args: Any) -> None:
            acknowledged.set()
            if original_disconnect is not None:
                original_disconnect(*args)
            disconnected.set()

        client.on_subscribe = on_subscribe
        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        delay = 1
        try:
            while not self._closed and not self._owner._closing:
                driver = MqttEventLoop(client, on_failure=disconnected.set)
                disconnected.clear()
                acknowledged.clear()
                accepted = False
                try:
                    async with asyncio.timeout(MQTT_CONNECT_TIMEOUT):
                        await driver.async_connect(host, port)
                        await acknowledged.wait()
                    if not accepted:
                        raise ConnectionError("MQTT connection was not accepted")
                    connected_at = time.monotonic()
                    await self._monitor(client, disconnected)
                    if time.monotonic() - connected_at >= MQTT_RECOVERY_SECONDS:
                        delay = 1
                except OSError as error:
                    _LOGGER.debug(
                        "MQTT connection attempt failed (%s)", type(error).__name__
                    )
                finally:
                    self._subscription = "disconnected"
                    await driver.async_close()
                if not self._closed and not self._owner._closing:
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 15)
        finally:
            client.on_subscribe = original_subscribe
            client.on_connect = original_connect
            client.on_disconnect = original_disconnect

    async def async_close(self) -> None:
        """Prevent new requests and drain the owned connection task."""
        self._closed = True
        task = self._task
        if task is None:
            return
        task.cancel()
        interrupted = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.done():
                    interrupted = True
        if not task.cancelled():
            task.result()
        if interrupted:
            raise asyncio.CancelledError
