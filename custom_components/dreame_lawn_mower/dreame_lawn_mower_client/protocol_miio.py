"""Optional transport for legacy MiIO protocol consumers."""

from __future__ import annotations

import logging
from threading import Thread
from typing import Any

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
        if self._thread is None:
            self._thread = Thread(target=self._api_task, daemon=True)
            self._thread.start()

        self._queue.put((callback, command, parameters, retry_count))

    def set_credentials(self, ip: str, token: str | None) -> None:
        token_bytes = bytes.fromhex(token or 32 * "0")
        if self.ip != ip or self.token != token_bytes:
            self.ip = ip
            self.port = 54321
            self.token = token_bytes
            self._discovered = False

    @property
    def connected(self) -> bool:
        return self._discovered

    def disconnect(self) -> None:
        self._discovered = False
        if self._thread:
            self._queue.stop()
