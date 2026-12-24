"""Legacy protocol facade and MiIO transport compatibility."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .exceptions import DeviceException
from .protocol_cloud import (
    DreameMowerDreameHomeCloudProtocol,
    _app_action_response_log_value,
    _cloud_request_log_value,
    _post_cloud_response,
    _read_cloud_response_text_with_deadline,
    _set_cloud_response_timeout,
)
from .protocol_queue import ResponseCallback

if TYPE_CHECKING:
    from .protocol_miio import DreameMowerDeviceProtocol as DreameMowerDeviceProtocol

_LOGGER = logging.getLogger(__name__)


def __getattr__(name: str) -> object:
    """Keep the original explicit import available without loading MiIO for cloud."""
    if name == "DreameMowerDeviceProtocol":
        from .protocol_miio import DreameMowerDeviceProtocol

        return DreameMowerDeviceProtocol
    raise AttributeError(name)


class DreameMowerProtocol:
    def __init__(
        self,
        ip: str | None = None,
        token: str | None = None,
        username: str | None = None,
        password: str | None = None,
        country: str | None = None,
        prefer_cloud: bool = True,
        account_type: str = "dreame",
        device_id: str | None = None,
    ) -> None:
        if account_type != "dreame" and account_type != "mova":
            raise DeviceException(
                "DreameMowerProtocol: unsupported account_type: %s", account_type) from None

        if not prefer_cloud:
            raise DeviceException(
                "DreameMowerProtocol: work only with cloud") from None

        self.prefer_cloud = prefer_cloud
        self._connected = False
        self._mac: str | None = None
        self._account_type = account_type

        self.prefer_cloud = True
        self.device: DreameMowerDeviceProtocol | None = None

        self.cloud = DreameMowerDreameHomeCloudProtocol(
            username, password, country, device_id, account_type)
        self.device_cloud = self.cloud

    def set_credentials(
        self, ip: str, token: str, mac: str | None = None, account_type: str = "mi"
    ) -> None:
        if ip and token and account_type == "mi":
            if self.device:
                self.device.set_credentials(ip, token)
            else:
                from .protocol_miio import DreameMowerDeviceProtocol

                self.device = DreameMowerDeviceProtocol(ip, token)
        else:
            self.device = None
        self._mac = mac
        self._account_type = account_type

    def connect(
        self,
        message_callback: ResponseCallback | None = None,
        connected_callback: Callable[[], None] | None = None,
        retry_count: int = 1,
    ) -> Any:
        info = self.cloud.connect(message_callback, connected_callback)
        if info:
            self._connected = True
        return info

    def disconnect(self) -> None:
        disconnected_protocols: set[int] = set()
        for cloud in (self.cloud, self.device_cloud):
            if cloud is None or id(cloud) in disconnected_protocols:
                continue
            disconnected_protocols.add(id(cloud))
            cloud.disconnect()
        self._connected = False

    def send_async(
        self,
        callback: ResponseCallback,
        method: str,
        parameters: Any = None,
        retry_count: int = 0,
    ) -> None:
        if not self.device_cloud:
            raise DeviceException("Cloud connection missing") from None

        if not self.device_cloud.logged_in:
            # Use different session for device cloud
            self.device_cloud.login()
            if self.device_cloud.logged_in and not self.device_cloud.device_id:
                if self.cloud.device_id:
                    self.device_cloud._did = self.cloud.device_id
                elif self._mac:
                    self.device_cloud.get_info(self._mac)

        if not self.device_cloud.logged_in:
            raise DeviceException(
                "Unable to login to device over cloud") from None

        def cloud_callback(response: Any) -> None:
            self._connected = response is not None
            callback(response)

        self.device_cloud.send_async(
            cloud_callback, method, parameters=parameters, retry_count=retry_count)

    def send(
        self,
        method: str,
        parameters: Any = None,
        retry_count: int = 0,
        *,
        deadline: float | None = None,
    ) -> Any:
        if not self.device_cloud:
            raise DeviceException("Cloud connection missing") from None

        if not self.device_cloud.logged_in:
            _LOGGER.info("send: Not logged in over cloud. Try to log in.")
            # Use different session for device cloud
            if deadline is None:
                self.device_cloud.login()
            else:
                self.device_cloud.login(deadline=deadline)
            if self.device_cloud.logged_in and not self.device_cloud.device_id:
                if self.cloud.device_id:
                    _LOGGER.info("send: cloud device id")
                    self.device_cloud._did = self.cloud.device_id
                elif self._mac:
                    _LOGGER.info("send: using _mac")
                    if deadline is None:
                        self.device_cloud.get_info(self._mac)
                    else:
                        self.device_cloud.get_info(self._mac, deadline=deadline)

        if not self.device_cloud.logged_in:
            raise DeviceException(
                "Unable to login to device over cloud") from None

        _LOGGER.debug("DreameMowerProtocol.send %s %s", method, parameters)
        if deadline is None:
            response = self.device_cloud.send(
                method, parameters=parameters, retry_count=retry_count,
            )
        else:
            response = self.device_cloud.send(
                method, parameters=parameters, retry_count=retry_count, deadline=deadline,
            )
        _LOGGER.debug("DreameMowerProtocol.send response %s", response)
        return response

    def get_properties(
        self,
        parameters: Any = None,
        retry_count: int = 1,
        *,
        deadline: float | None = None,
    ) -> Any:
        if deadline is None:
            return self.send(
                "get_properties",
                parameters=parameters,
                retry_count=retry_count,
            )
        return self.send(
            "get_properties",
            parameters=parameters,
            retry_count=retry_count,
            deadline=deadline,
        )

    def set_property(
        self, siid: int, piid: int, value: Any = None, retry_count: int = 0
    ) -> Any:
        return self.set_properties(
            [
                {
                    "did": f"{siid}.{piid}" if not self.dreame_cloud else str(self.cloud.device_id),
                    "siid": siid,
                    "piid": piid,
                    "value": value,
                }
            ],
            retry_count=retry_count,
        )

    def set_properties(self, parameters: Any = None, retry_count: int = 0) -> Any:
        return self.send("set_properties", parameters=parameters, retry_count=retry_count)

    def action_async(
        self,
        callback: ResponseCallback,
        siid: int,
        aiid: int,
        parameters: Any = [],
        retry_count: int = 0,
    ) -> None:
        if parameters is None:
            parameters = []

        _LOGGER.debug("Send Action Async: %s.%s %s", siid, aiid, parameters)
        self.send_async(
            callback,
            "action",
            parameters={
                "did": f"{siid}.{aiid}" if not self.dreame_cloud else str(self.cloud.device_id),
                "siid": siid,
                "aiid": aiid,
                "in": parameters,
            },
            retry_count=retry_count,
        )

    def action(
        self, siid: int, aiid: int, parameters: Any = [], retry_count: int = 0
    ) -> Any:
        if parameters is None:
            parameters = []

        _LOGGER.debug("Send Action: %s.%s %s", siid, aiid, parameters)
        return self.send(
            "action",
            parameters={
                "did": f"{siid}.{aiid}" if not self.dreame_cloud else str(self.cloud.device_id),
                "siid": siid,
                "aiid": aiid,
                "in": parameters,
            },
            retry_count=retry_count,
        )

    @property
    def connected(self) -> bool:
        if not self.device_cloud:
            raise DeviceException("Cloud connection missing") from None
        return bool(self.device_cloud.logged_in and self.device_cloud.connected and self._connected)

    @property
    def dreame_cloud(self) -> bool:
        if not self.cloud:
            raise DeviceException("Cloud connection missing") from None
        return self.cloud.dreame_cloud
