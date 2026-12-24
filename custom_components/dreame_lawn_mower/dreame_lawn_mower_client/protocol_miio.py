"""Optional transport for legacy MiIO protocol consumers."""

from __future__ import annotations

import logging
from threading import Lock, Thread
from typing import Any

from .exceptions import DeviceException
from .protocol_queue import RequestQueue, ResponseCallback, run_callback_queue

try:
    from miio.miioprotocol import MiIOProtocol
except ModuleNotFoundError as exc:
    if exc.name != "miio":
        raise
    raise ModuleNotFoundError(
        "Legacy MiIO transport requires homeassistant-dreame-lawn-mower[miio]",
        name="miio",
    ) from exc

_LOGGER = logging.getLogger(__name__)


class DreameMowerDeviceProtocol(MiIOProtocol):
    def __init__(self, ip: str, token: str) -> None:
        super().__init__(ip, token, 0, 0, True, 2)
        self._queue = RequestQueue()
        self._lifecycle_lock = Lock()
        self._closed = False
        self._thread: Thread | None = None
        self.set_credentials(ip, token)

    def _api_task(self) -> None:
        run_callback_queue(self._queue, self.send, _LOGGER)

    def send_async(
        self,
        callback: ResponseCallback | None,
        command: str,
        parameters: Any = None,
        retry_count: int = 2,
    ) -> None:
        with self._lifecycle_lock:
            if not self._closed:
                if self._thread is None:
                    worker = Thread(target=self._api_task, daemon=True)
                    worker.start()
                    self._thread = worker
                self._queue.put((callback, command, parameters, retry_count))
                return

        # No worker will handle this request. Notify outside the lock so the
        # callback can safely call disconnect again.
        if callback is None:
            raise DeviceException("MiIO transport is disconnected")
        try:
            callback(None)
        except Exception as err:
            _LOGGER.warning("Legacy request callback failed (%s)", type(err).__name__)

    def set_credentials(self, ip: str, token: str | None) -> None:
        token_bytes = bytes.fromhex(token or 32 * "0")
        if self.ip != ip or self.token != token_bytes:
            self.ip = ip
            self.port = 54321
            self.token = token_bytes
            self._discovered = False

    @property
    def connected(self) -> bool:
        return not self._closed and self._discovered

    def disconnect(self) -> None:
        with self._lifecycle_lock:
            self._closed = True
            self._discovered = False
            if self._thread:
                self._queue.stop()
