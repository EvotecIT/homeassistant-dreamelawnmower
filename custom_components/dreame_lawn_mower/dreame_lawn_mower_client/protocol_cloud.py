"""Dreame Home cloud transport and authentication protocol."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import json
import hmac
import requests
import queue
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from threading import RLock, Thread, Timer, local
from time import sleep
import time
import locale
from datetime import datetime
from paho.mqtt import client as mqtt_client
from typing import TYPE_CHECKING, Any, Dict, Mapping, NotRequired, Optional, Tuple, TypeVar, TypedDict
from Crypto.Cipher import ARC4
from miio.miioprotocol import MiIOProtocol

from .exceptions import (
    DeviceException, DreameLawnMowerCloudAPIError, DreameLawnMowerConnectionError,
)
from .cloud_auth import CloudAuthentication, parse_cloud_authentication
from .cloud_files import interim_file_params, interim_file_result
from .cloud_history import history_params, history_result
from .cloud_video import VIDEO_READ_PATHS, video_read_params, video_read_result
from .cloud_wire import (
    cloud_device_list_page,
    FIRMWARE_APPROVAL_PATH,
    APP_PLUGIN_PATH, DEVICE_INFO_PATH, DEVICE_LIST_PATH, DEVICE_METADATA_PATHS,
    cloud_batch_data_params, cloud_device_info_data,
    cloud_device_list_data, cloud_headers, cloud_login_data, cloud_plugin_params,
    cloud_properties_params, cloud_rpc_params, cloud_rpc_path, cloud_strings,
)
from .deadline import DeadlineExceededError, run_with_deadline
from .mqtt_tls import create_cloud_mqtt_ssl_context
from .client_mqtt_connection import NativeMqttConnection
from .protocol_queue import RequestQueue, ResponseCallback, run_callback_queue

if TYPE_CHECKING:
    from paho.mqtt.enums import CallbackAPIVersion

_LOGGER = logging.getLogger(__name__)
_TX_VIDEO_API_PATH = "/dreame-third-video/tx/"
_REDACTED_TX_VIDEO_PAYLOAD = "<redacted TX video payload>"
_INTERIM_FILE_API_PATH = "/dreame-user-iot/iotfile/getDownloadUrl"
_REDACTED_INTERIM_FILE_PAYLOAD = "<redacted interim file payload>"
_CLOUD_PROPERTIES_API_PATH = "/dreame-user-iot/iotstatus/props"
_REDACTED_CLOUD_PROPERTIES_PAYLOAD = "<redacted cloud properties payload>"
_REDACTED_APP_ACTION_RESPONSE = "<redacted app action response>"
_DEADLINE_RESPONSE_CHUNK_BYTES = 8 * 1024
_MAX_DEADLINE_RESPONSE_BYTES = 1024 * 1024
_READ_RETRY_DELAYS_SECONDS = (0.25, 1.0)
_CLOUD_DISCONNECT_TIMEOUT_SECONDS = 2.0



def _cloud_request_log_value(url: str, value: Any) -> Any:
    """Hide sensitive cloud request and response material from logs."""
    if _TX_VIDEO_API_PATH in url and value is not None:
        return _REDACTED_TX_VIDEO_PAYLOAD
    if _INTERIM_FILE_API_PATH in url and value is not None:
        return _REDACTED_INTERIM_FILE_PAYLOAD
    if _CLOUD_PROPERTIES_API_PATH in url and value is not None:
        return _REDACTED_CLOUD_PROPERTIES_PAYLOAD
    return value
def _app_action_response_log_value(value: Any, *, redact: bool) -> Any:
    """Hide private point-cloud object names from app-action response logs."""
    if redact and value is not None:
        return _REDACTED_APP_ACTION_RESPONSE
    return value
def _set_cloud_response_timeout(response: Any, timeout: float) -> None:
    """Apply the remaining overall deadline to a streamed response socket."""
    raw = getattr(response, "raw", None)
    raw_fp = getattr(raw, "_fp", None)
    response_fp = getattr(raw_fp, "fp", None)
    response_raw = getattr(response_fp, "raw", None)
    candidates = (
        response,
        raw,
        getattr(raw, "_sock", None),
        raw_fp,
        response_fp,
        response_raw,
        getattr(response_raw, "_sock", None),
    )
    for candidate in candidates:
        set_timeout = getattr(candidate, "settimeout", None)
        if callable(set_timeout):
            set_timeout(timeout)
            return
    raise requests.exceptions.Timeout(
        "The cloud response deadline could not be enforced."
    )
def _read_cloud_response_text_with_deadline(
    response: Any,
    *,
    deadline: float,
    max_bytes: int = _MAX_DEADLINE_RESPONSE_BYTES,
) -> str:
    """Read a bounded response body while enforcing an absolute deadline."""
    raw = getattr(response, "raw", None)
    read_chunk = getattr(raw, "read1", None)
    if not callable(read_chunk):
        raise requests.exceptions.Timeout(
            "The cloud response deadline could not be enforced."
        )

    content = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise requests.exceptions.Timeout("The cloud response timed out.")
        _set_cloud_response_timeout(response, remaining)
        chunk = read_chunk(
            min(
                _DEADLINE_RESPONSE_CHUNK_BYTES,
                max_bytes + 1 - len(content),
            ),
            decode_content=True,
        )
        if time.monotonic() >= deadline:
            raise requests.exceptions.Timeout("The cloud response timed out.")
        if not chunk:
            break
        content.extend(chunk)
        if len(content) > max_bytes:
            raise ValueError("The cloud response exceeded the maximum size.")

    encoding = getattr(response, "encoding", None) or "utf-8"
    return content.decode(encoding)
def _post_cloud_response(
    session: Any,
    url: str,
    request_options: dict[str, Any],
    *,
    deadline: float | None,
    on_dispatch: Callable[[], None] | None = None,
    run_in_worker: bool = True,
) -> Any:
    """Post while bounding the response-header phase by an absolute deadline."""
    def post() -> Any:
        if on_dispatch is not None:
            on_dispatch()
        return session.post(url, **request_options)

    if deadline is None or not run_in_worker:
        return post()
    try:
        return run_with_deadline(
            post,
            deadline=deadline,
        )
    except DeadlineExceededError as err:
        raise requests.exceptions.Timeout(
            "The cloud response timed out."
        ) from err


_OperationResult = TypeVar("_OperationResult")


class _MqttClientOptions(TypedDict):
    client_id: str
    clean_session: bool
    userdata: DreameMowerDreameHomeCloudProtocol
    # Paho 2's enum is imported only for typing; Paho 1.6 does not supply it.
    callback_api_version: NotRequired[CallbackAPIVersion]


class DreameMowerDreameHomeCloudProtocol:
    def __init__(
        self,
        username: str | None,
        password: str | None,
        country: str | None = "cn",
        did: str | None = None,
        account_type: str = "dreame",
    ) -> None:
        self.two_factor_url = None
        self._account_type = account_type
        self._username = username
        self._password = password
        self._country = country
        self._location: str | None = country
        self._did = did
        self._request_lock = RLock()
        self._deadline_operation_state = local()
        self._disconnect_pending = False
        self._shutdown_requested = False
        self._disconnect_cleanup_thread: Thread | None = None
        self._session = requests.session()
        self._queue = RequestQueue()
        self._thread: Thread | None = None
        self._id = random.randint(1, 100)
        self._reconnect_timer: Timer | None = None
        self._native_authentication_request: Callable[[], None] | None = None
        self._native_mqtt_connection: NativeMqttConnection | None = None
        self._host: str | None = None
        self._model: str | None = None
        self._ti: str | None = None
        self._fail_count = 0
        self._connected = False
        self._client_connected = False
        self._client_connecting = False
        self._client: mqtt_client.Client | None = None
        self._message_callback: ResponseCallback | None = None
        self._connected_callback: Callable[[], None] | None = None
        self._logged_in: bool | None = None
        self._stream_key: str | None = None
        self._client_key: str | None = None
        self._secondary_key: str | None = None
        self._key_expire: float | None = None
        self._key: str | None = None
        self._uid: str | None = None
        self._uuid: str | None = None
        self._strings: Sequence[str] | None = None

    def _operation_lock(self) -> RLock:
        """Return the shared cloud lock, including legacy constructed fixtures."""
        lock = getattr(self, "_request_lock", None)
        if lock is None:
            lock = RLock()
            self._request_lock = lock
        return lock

    def _deadline_operation_runs_in_worker(self) -> bool:
        """Return whether this thread owns a deadline-bounded cloud operation."""
        state = getattr(self, "_deadline_operation_state", None)
        return bool(state is not None and getattr(state, "active", False))

    @asynccontextmanager
    async def async_rpc_operation(self, *, deadline: float) -> AsyncIterator[int]:
        """Reserve a request ID while excluding both legacy threads and async reads."""
        if not math.isfinite(deadline):
            raise ValueError("Device RPC deadline must be finite")
        gate = getattr(self, "_async_rpc_gate", None)
        if gate is None:
            gate = asyncio.Lock()
            self._async_rpc_gate = gate
        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                # RLock alone cannot distinguish tasks on the event-loop thread.
                async with gate:
                    lock = self._operation_lock()
                    while not lock.acquire(blocking=False):
                        await asyncio.sleep(0.01)
                    try:
                        if self._shutdown_is_requested():
                            raise DreameLawnMowerConnectionError(
                                "Device RPC owner is shutting down"
                            )
                        if time.monotonic() >= deadline:
                            raise TimeoutError
                        request_id = self._reserve_request_id()
                        yield request_id
                    finally:
                        # Acquire/release on this same thread; never delegate
                        # RLock acquisition to an executor that may outlive us.
                        lock.release()
        except TimeoutError as err:
            raise DreameLawnMowerConnectionError("Device RPC timed out") from err

    def _reserve_request_id(self) -> int:
        """Reserve once under the operation lock before any RPC is dispatched."""
        self._id += 1
        return self._id

    def _disconnect_is_pending(self) -> bool:
        """Return whether teardown is waiting for an active transport to exit."""
        return bool(getattr(self, "_disconnect_pending", False))

    def _shutdown_is_requested(self) -> bool:
        """Return whether this protocol instance has started permanent teardown."""
        return bool(getattr(self, "_shutdown_requested", False))

    def _run_serialized_operation(
        self,
        operation: Callable[[], _OperationResult],
        *,
        deadline: float | None,
    ) -> _OperationResult | None:
        """Keep the shared lock with a deadline worker until transport exits."""
        def run_if_active() -> _OperationResult | None:
            if self._shutdown_is_requested():
                return None
            return operation()

        if self._shutdown_is_requested():
            return None
        if deadline is None or self._deadline_operation_runs_in_worker():
            with self._operation_lock_with_deadline(deadline):
                return run_if_active()

        state = getattr(self, "_deadline_operation_state", None)
        if state is None:
            state = local()
            self._deadline_operation_state = state

        def run() -> _OperationResult | None:
            state.active = True
            try:
                with self._operation_lock_with_deadline(deadline):
                    return run_if_active()
            finally:
                state.active = False

        try:
            return run_with_deadline(run, deadline=deadline)
        except DeadlineExceededError as err:
            raise requests.exceptions.Timeout(
                "The cloud operation timed out."
            ) from err

    @contextmanager
    def _operation_lock_with_deadline(
        self,
        deadline: float | None,
    ) -> Iterator[None]:
        """Acquire the shared cloud lock without exceeding an overall deadline."""
        lock = self._operation_lock()
        if deadline is None:
            with lock:
                yield
            return

        remaining = deadline - time.monotonic()
        if remaining <= 0 or not lock.acquire(timeout=remaining):
            raise requests.exceptions.Timeout(
                "The cloud operation timed out waiting for the shared request lock."
            )
        try:
            if time.monotonic() >= deadline:
                raise requests.exceptions.Timeout("The cloud operation timed out.")
            yield
        finally:
            lock.release()

    def _api_task(self) -> None:
        run_callback_queue(self._queue, self._api_call, _LOGGER, delay=0.1)

    def _protocol_strings(self) -> Sequence[str]:
        """Return the shared vendor wire definition, including before login."""
        if self._strings is None:
            self._strings = cloud_strings(self._account_type)
        return self._strings

    def _api_call_async(
        self,
        callback: ResponseCallback,
        url: str,
        params: Any = None,
        retry_count: int = 2,
    ) -> None:
        if self._thread is None:
            self._thread = Thread(target=self._api_task, daemon=True)
            self._thread.start()

        self._queue.put((callback, url, params, retry_count))

    def _api_call(
        self,
        url: str,
        params: Any = None,
        retry_count: int = 2,
        timeout: float = 20,
        *,
        deadline: float | None = None,
        redact_response: bool = False,
        on_dispatch: Callable[[], None] | None = None,
    ) -> Any:
        return self.request(
            f"{self.get_api_url()}/{url}",
            json.dumps(params, separators=(",", ":")
                       ) if params is not None else None,
            retry_count,
            timeout,
            deadline=deadline,
            redact_response=redact_response,
            on_dispatch=on_dispatch,
        )

    def get_api_url(self) -> str:
        strings = self._protocol_strings()
        return f"https://{self._country}{strings[0]}:{strings[1]}"

    @property
    def device_id(self) -> str | None:
        return self._did

    @property
    def dreame_cloud(self) -> bool:
        return True

    @property
    def object_name(self) -> str:
        return f"{self._model}/{self._uid}/{str(self._did)}/0"

    @property
    def logged_in(self) -> bool | None:
        return self._logged_in

    @property
    def connected(self) -> bool:
        return self._connected and self._client_connected

    def _reconnect_timer_cancel(self) -> None:
        reconnect_timer = getattr(self, "_reconnect_timer", None)
        if reconnect_timer is not None:
            reconnect_timer.cancel()
        self._reconnect_timer = None

    def _reconnect_timer_task(self) -> None:
        self._reconnect_timer_cancel()
        if self._client_connecting and self._client_connected:
            self._client_connected = False
            _LOGGER.warning("Device client reconnect failed! Retrying...")

    def _set_client_key(self) -> bool:
        client = self._client
        if client is None:
            return False
        if self._client_key != self._key:
            self._client_key = self._key
            client.username_pw_set(self._uuid, self._client_key)
            return True
        return False

    @staticmethod
    def _on_client_connect(
        client: mqtt_client.Client,
        self: DreameMowerDreameHomeCloudProtocol,
        flags: object,
        rc: object,
        properties: object = None,
    ) -> None:
        # Paho 2 maps MQTT 3 CONNACK values to MQTT 5 reason codes.
        rc = getattr(rc, "value", rc)
        strings = self._protocol_strings()
        if self._shutdown_is_requested():
            return
        self._client_connecting = False
        self._reconnect_timer_cancel()
        if rc == 0:
            if not self._client_connected:
                self._client_connected = True
                _LOGGER.debug("Connected to the device client")
            topic = f"/{strings[7]}/{self._did}/{self._uid}/{self._model}/{self._country}/"
            if self._native_mqtt_connection is not None:
                self._native_mqtt_connection.subscribe(client, topic)
            else:
                client.subscribe(topic)
            if self._connected_callback:
                try:
                    self._connected_callback()
                except:
                    pass
        else:
            _LOGGER.warning("Device client connection failed: %s", rc)
            self._client_connected = False
            if not self._set_client_key() and rc in (4, 5, 134, 135):
                # MQTT 3 CONNACK authentication rejection is reported here,
                # including revoked tokens that have not reached their expiry.
                if self._native_authentication_request is not None:
                    self._native_authentication_request()
                else:
                    self.login()

    @staticmethod
    def _on_client_disconnect(
        client: mqtt_client.Client, self: DreameMowerDreameHomeCloudProtocol,
        flags_or_rc: object, reason_code: object = None, properties: object = None,
    ) -> None:
        # Paho 1 passes an integer directly, v2 inserts disconnect flags.
        rc = (flags_or_rc if reason_code is None
              else getattr(reason_code, "value", reason_code))
        if getattr(self, "_shutdown_requested", False):
            self._reconnect_timer_cancel()
            self._client_connected = False
            self._client_connecting = False
            return
        if self._native_mqtt_connection is not None:
            # The asyncio owner retries without the legacy timer that used to
            # clear this flag. HTTP reachability cannot imply MQTT connectivity.
            self._reconnect_timer_cancel()
            self._client_connected = False
            self._client_connecting = True
        if rc != 0 and not self._set_client_key():
            if rc in (5, 135) and self._key_expire:
                if self._native_authentication_request is not None:
                    self._native_authentication_request()
                else:
                    self.login()
            if self._client_connected:
                if not self._client_connecting:
                    self._client_connecting = True
                    _LOGGER.info(
                        "Device Client disconnected (%s) Reconnecting...", rc)
                self._reconnect_timer_cancel()
                if self._native_mqtt_connection is None:
                    self._reconnect_timer = Timer(10, self._reconnect_timer_task)
                    self._reconnect_timer.start()

    @staticmethod
    def _on_client_message(
        client: mqtt_client.Client,
        self: DreameMowerDreameHomeCloudProtocol,
        message: mqtt_client.MQTTMessage,
    ) -> None:
        if self._message_callback:
            try:
                _LOGGER.debug("Device message received (%s bytes)", len(message.payload))
                response = json.loads(message.payload.decode("utf-8"))
                if "data" in response and response["data"]:
                    self._message_callback(response["data"])
            except Exception as err:
                _LOGGER.error("Device message handling failed (%s)", type(err).__name__)

    @staticmethod
    def get_random_agent_id() -> str:
        letters = "ABCDEF"
        result_str = "".join(random.choice(letters) for i in range(13))
        return result_str

    def _handle_device_info(self, info: Mapping[str, Any]) -> None:
        # Native HTTP can supply device info before the legacy MQTT login.
        strings = self._strings or cloud_strings(self._account_type)
        uid = info[strings[8]]
        did = info["did"]
        model = info[strings[35]]
        host = info[strings[9]]
        prop = info[strings[10]]
        properties = json.loads(prop) if prop else {}
        # Parse the complete response before changing the current identity.
        # Missing stream credentials intentionally retain the last known key.
        has_stream_key = strings[11] in properties
        stream_key = properties[strings[11]] if has_stream_key else None
        with self._operation_lock():
            if self._shutdown_is_requested():
                return
            self._uid = uid
            self._did = did
            self._model = model
            self._host = host
            if has_stream_key:
                self._stream_key = stream_key

    def connect(
        self,
        message_callback: ResponseCallback | None = None,
        connected_callback: Callable[[], None] | None = None,
    ) -> Mapping[str, Any] | None:
        with self._operation_lock():
            if self._shutdown_is_requested():
                return None
            return self._connect_unlocked(message_callback, connected_callback)

    def _connect_unlocked(
        self,
        message_callback: ResponseCallback | None = None,
        connected_callback: Callable[[], None] | None = None,
    ) -> Mapping[str, Any] | None:
        if self._disconnect_is_pending() or not self._logged_in:
            return None
        info = self.get_device_info()
        return self._connect_device_info_unlocked(
            info, message_callback, connected_callback,
        )

    def _connect_device_info_unlocked(
        self,
        info: Mapping[str, Any] | None,
        message_callback: ResponseCallback | None = None,
        connected_callback: Callable[[], None] | None = None,
        *,
        nonblocking: bool = False,
    ) -> Mapping[str, Any] | None:
        """Start MQTT from fetched device information while holding the owner lock."""
        strings = self._protocol_strings()
        if self._disconnect_is_pending() or not self._logged_in or not info:
            return None
        if message_callback:
            self._message_callback = message_callback
            self._connected_callback = connected_callback
            if self._client is None:
                _LOGGER.debug("Connecting to the device client")
                try:
                    if self._host is None:
                        raise DreameLawnMowerConnectionError("Cloud MQTT host is missing")
                    host = self._host.split(":")
                    # HA 2025.1 supplies Paho 1.6; Paho 2 adds an
                    # explicit callback version with the same handlers.
                    client_options: _MqttClientOptions = {
                        "client_id": f"{strings[53]}{self._uid}{strings[54]}{DreameMowerDreameHomeCloudProtocol.get_random_agent_id()}{strings[54]}{host[0]}",
                        "clean_session": True,
                        "userdata": self,
                    }
                    if hasattr(mqtt_client, "CallbackAPIVersion"):
                        client_options["callback_api_version"] = mqtt_client.CallbackAPIVersion.VERSION2
                    self._client = mqtt_client.Client(**client_options)
                    self._client.on_connect = DreameMowerDreameHomeCloudProtocol._on_client_connect
                    self._client.on_disconnect = DreameMowerDreameHomeCloudProtocol._on_client_disconnect
                    self._client.on_message = DreameMowerDreameHomeCloudProtocol._on_client_message
                    self._client.reconnect_delay_set(1, 15)
                    self._client.tls_set_context(
                        create_cloud_mqtt_ssl_context()
                    )
                    self._client.tls_insecure_set(False)
                    self._set_client_key()
                    if self._native_mqtt_connection is not None:
                        self._native_mqtt_connection.request(
                            self._client, host[0], int(host[1])
                        )
                    elif nonblocking:
                        self._client.connect_async(host[0], int(host[1]), 50)
                    else:
                        self._client.connect(host[0], int(host[1]), 50)
                    if self._native_mqtt_connection is None:
                        self._client.loop_start()
                except Exception as e:
                    _LOGGER.error("Connect failed (%s)", type(e).__name__)
                    pass
            elif not self._client_connected:
                _LOGGER.error("Not connected to the device client")
                self._set_client_key()
        if self._disconnect_is_pending():
            return None
        self._connected = True
        return info

    def _apply_authentication(self, authentication: CloudAuthentication) -> None:
        """Adopt validated account credentials while holding the operation lock."""
        if self._shutdown_is_requested() or authentication.expires_at <= time.time():
            raise DreameLawnMowerConnectionError("Cloud authentication is no longer active")
        self._strings = cloud_strings(self._account_type)
        self._key = authentication.token
        self._secondary_key = authentication.refresh_token
        self._key_expire = authentication.expires_at
        self._uuid = authentication.user_id
        self._location = authentication.region or self._location
        self._ti = authentication.tenant
        self._logged_in = True

    def login(
        self,
        timeout: float = 10,
        *,
        deadline: float | None = None,
    ) -> bool | None:
        return self._run_serialized_operation(
            lambda: self._login_unlocked(timeout, deadline=deadline),
            deadline=deadline,
        )

    def _login_unlocked(
        self,
        timeout: float = 10,
        *,
        deadline: float | None = None,
    ) -> bool | None:
        self._session.close()
        self._session = requests.session()
        self._logged_in = False

        strings = self._strings
        if strings is None:
            strings = cloud_strings(self._account_type)
            self._strings = strings

        try:
            data = cloud_login_data(
                strings, self._username, self._password, self._secondary_key
            )
            headers = cloud_headers(strings, self._country, self._ti)

            request_timeout = timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise requests.exceptions.Timeout(
                        "The cloud login timed out."
                    )
                request_timeout = min(request_timeout, remaining)
            request_options = {
                "headers": headers,
                "data": data,
                "timeout": request_timeout,
            }
            if deadline is not None:
                request_options["stream"] = True
            response = _post_cloud_response(
                self._session,
                self.get_api_url() + strings[17],
                request_options,
                deadline=deadline,
                run_in_worker=not self._deadline_operation_runs_in_worker(),
            )
            if deadline is not None:
                try:
                    response_text = _read_cloud_response_text_with_deadline(
                        response,
                        deadline=deadline,
                    )
                finally:
                    response.close()
            else:
                response_text = response.text
            if response.status_code == 200:
                data = json.loads(response_text)
                if strings[18] in data and not self._disconnect_is_pending():
                    authentication = parse_cloud_authentication(
                        data, strings, now=time.time(),
                        tenant=self._ti, region=self._location,
                    )
                    self._apply_authentication(authentication)
            else:
                try:
                    data = json.loads(response_text)
                    if "error_description" in data and "refresh token" in data["error_description"]:
                        self._secondary_key = None
                        return self.login(timeout=timeout, deadline=deadline)
                except:
                    pass
                # Login payloads, headers, and server responses can contain
                # account credentials or tokens, including on malformed replies.
                _LOGGER.error("Login failed: HTTP %s", response.status_code)
        except requests.exceptions.Timeout as err:
            response = None
            _LOGGER.warning(
                "Login Failed: Read timed out. (read timeout=%s)",
                timeout,
            )
            if deadline is not None:
                raise requests.exceptions.Timeout(
                    "The cloud login timed out."
                ) from err
        except Exception as ex:
            response = None
            _LOGGER.error("Login failed: %s", type(ex).__name__)

        if self._logged_in and not self._disconnect_is_pending():
            self._fail_count = 0
            self._connected = True
        return self._logged_in

    def get_devices(
        self,
        retry_count: int = 2,
        timeout: float = 20,
        *,
        deadline: float | None = None,
    ) -> Any:
        strings = self._protocol_strings()
        response = self._api_call(
            f"{strings[23]}/{strings[24]}/{strings[27]}/{strings[28]}",
            retry_count=retry_count,
            timeout=timeout,
            deadline=deadline,
        )
        _LOGGER.debug(
            "DreameMowerDreameHomeCloudProtocol.get_devices %s", response)
        if response:
            if "data" in response and response["code"] == 0:
                return response["data"]
        return None

    def get_device_list_v2(
        self,
        current: int = 1,
        size: int = 20,
        lang: str | None = None,
        master: bool | None = None,
        shared_status: int | None = None,
    ) -> dict[str, Any] | None:
        response = self.request(
            f"{self.get_api_url()}{DEVICE_LIST_PATH}",
            cloud_device_list_data(current, size, lang, master, shared_status),
        )
        if response and "data" in response and response["code"] == 0:
            return cloud_device_list_page(response["data"])
        return None

    def get_device_info_v2(
        self,
        lang: str | None = None,
        retry_count: int = 2,
        timeout: float = 20,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any] | None:
        response = self.request(
            f"{self.get_api_url()}{DEVICE_INFO_PATH}",
            cloud_device_info_data(self._did, lang),
            retry_count=retry_count,
            timeout=timeout,
            deadline=deadline,
        )
        if not response:
            return None
        if not isinstance(response, dict) or "code" not in response:
            raise DeviceException("Invalid cloud device info response")
        if "data" in response and response["code"] == 0:
            data = response["data"]
            if not isinstance(data, dict):
                raise DeviceException("Cloud device info is not an object")
            self._handle_device_info(data)
            return data
        return None

    def get_user_features(self, lang: str | None = None) -> Any:
        response = self.request(
            f"{self.get_api_url()}{DEVICE_METADATA_PATHS['features']}",
            cloud_device_info_data(self._did, lang),
        )
        if response and "data" in response and response["code"] == 0:
            return response["data"]
        return None

    def check_device_version(self, lang: str | None = None) -> Any:
        response = self.request(
            f"{self.get_api_url()}{DEVICE_METADATA_PATHS['firmware']}",
            cloud_device_info_data(self._did, lang),
        )
        if response and response.get("code") == 0 and "data" in response:
            return response["data"]
        return response

    def manual_firmware_update(self, lang: str | None = None) -> Any:
        return self.request(
            f"{self.get_api_url()}{FIRMWARE_APPROVAL_PATH}",
            cloud_device_info_data(self._did, lang),
            retry_count=0,
        )

    def get_device_otc_info(self, lang: str | None = None) -> Any:
        response = self.request(
            f"{self.get_api_url()}{DEVICE_METADATA_PATHS['otc']}",
            cloud_device_info_data(self._did, lang),
        )
        if response and "data" in response and response["code"] == 0:
            return response["data"]
        return None

    def get_tx_video_access_token(self, os: int = 1) -> Any:
        response = self.request(
            f"{self.get_api_url()}{VIDEO_READ_PATHS['access_token']}",
            json.dumps(video_read_params(
                "access_token", "", os=os,
            ), separators=(",", ":")),
        )
        return video_read_result(response)

    def get_tx_video_device_identity(
        self,
        access_token: str | None = None,
        os: int = 1,
    ) -> Any:
        if not self._uid:
            self.get_device_info_v2()
        response = self.request(
            f"{self.get_api_url()}{VIDEO_READ_PATHS['identity']}",
            json.dumps(video_read_params(
                "identity", self._did, access_token, os, self._uid, self._model,
            ), separators=(",", ":")),
        )
        return video_read_result(response)

    def pair_tx_video_device(
        self,
        access_token: str | None = None,
        os: int = 1,
    ) -> Any:
        if not self._uid or not self._model:
            self.get_device_info_v2()
        params = {"did": self._did, "os": os}
        if access_token:
            params["accesstoken"] = access_token
        if self._uid:
            params["uid"] = str(self._uid)
        if self._model:
            params["model"] = self._model

        response = self.request(
            f"{self.get_api_url()}/dreame-third-video/tx/dev/pair",
            json.dumps(params, separators=(",", ":")),
            retry_count=0,
        )
        if response and "data" in response and response["code"] == 0:
            return response["data"]
        return response

    def get_tx_video_user_eligibility(
        self,
        access_token: str | None = None,
        os: int = 1,
    ) -> Any:
        """Return the read-only TX video eligibility response for this device."""
        response = self.request(
            f"{self.get_api_url()}{VIDEO_READ_PATHS['eligibility']}",
            json.dumps(video_read_params(
                "eligibility", self._did, access_token, os,
            ), separators=(",", ":")),
            retry_count=0, timeout=5,
        )
        return video_read_result(response)

    def get_tx_video_p2p_info(
        self,
        access_token: str | None = None,
        os: int = 1,
    ) -> Any:
        response = self.request(
            f"{self.get_api_url()}{VIDEO_READ_PATHS['p2p']}",
            json.dumps(video_read_params(
                "p2p", self._did, access_token, os,
            ), separators=(",", ":")),
        )
        return video_read_result(response)

    def get_app_plugin_version(
        self,
        model: str | None = None,
        app_version_code: int = 2050300,
        os: int = 1,
    ) -> Any:
        response = self.get(
            f"{self.get_api_url()}{APP_PLUGIN_PATH}",
            params=cloud_plugin_params(model or self._model, app_version_code, os),
        )
        if response and "data" in response and response["code"] == 0:
            return response["data"]
        return None

    def get_device_info(
        self,
        retry_count: int = 2,
        timeout: float = 20,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any] | None:
        strings = self._protocol_strings()
        response = self._api_call(
            f"{strings[23]}/{strings[24]}/{strings[27]}/{strings[29]}",
            {"did": self._did},
            retry_count=retry_count,
            timeout=timeout,
            deadline=deadline,
        )
        if not response:
            return None
        if not isinstance(response, dict) or "code" not in response:
            raise DeviceException("Invalid cloud device info response")
        if "data" in response and response["code"] == 0:
            data = response["data"]
            if not isinstance(data, dict):
                raise DeviceException("Cloud device info is not an object")
            self._handle_device_info(data)
            response = self._api_call(
                f"{strings[23]}/{strings[25]}/{strings[30]}",
                {"did": self._did},
                retry_count=retry_count,
                timeout=timeout,
                deadline=deadline,
            )
            if response and (not isinstance(response, dict) or "code" not in response):
                raise DeviceException("Invalid cloud device metadata response")
            if response and "data" in response and response["code"] == 0:
                metadata = response["data"]
                if not isinstance(metadata, dict):
                    raise DeviceException("Cloud device metadata is not an object")
                if strings[31] in metadata:
                    container = metadata[strings[31]]
                    extra = container.get(strings[32]) if isinstance(container, dict) else None
                    if not isinstance(extra, dict):
                        raise DeviceException("Cloud device metadata properties are not an object")
                    data = {
                        **extra,
                        **data,
                    }
                else:
                    _LOGGER.debug(
                        "Get Device OTC Info Retrying with fallback...")
                    devices = self.get_devices(
                        retry_count=retry_count,
                        timeout=timeout,
                        deadline=deadline,
                    )
                    if devices is not None:
                        container = devices.get(strings[34]) if isinstance(devices, dict) else None
                        entries = container.get(strings[36]) if isinstance(container, dict) else None
                        if not isinstance(entries, list):
                            raise DeviceException("Invalid cloud device list response")
                        for candidate in entries:
                            if not isinstance(candidate, dict) or "did" not in candidate:
                                raise DeviceException("Invalid cloud device list entry")
                            if str(candidate["did"]) == self._did:
                                self._handle_device_info(candidate)
                                return candidate
                    _LOGGER.error("Get Device OTC Info Failed!")
                    return None
            return data
        return None

    def get_info(
        self,
        mac: str,
        *,
        deadline: float | None = None,
    ) -> tuple[str | None, str | None]:
        strings = self._protocol_strings()
        if self._did is not None:
            return " ", self._host
        devices = (
            self.get_devices()
            if deadline is None
            else self.get_devices(deadline=deadline)
        )
        if devices is not None:
            found = list(
                filter(
                    lambda d: str(d["mac"]) == mac,
                    devices[strings[34]][strings[36]],
                )
            )
            if len(found) > 0:
                self._handle_device_info(found[0])
                return " ", self._host
        return None, None

    def send_async(
        self,
        callback: ResponseCallback,
        method: str,
        parameters: Any,
        retry_count: int = 2,
    ) -> None:
        with self._operation_lock():
            if self._shutdown_is_requested():
                return None
            return self._send_async_unlocked(
                callback,
                method,
                parameters,
                retry_count,
            )

    def _send_async_unlocked(
        self,
        callback: ResponseCallback,
        method: str,
        parameters: Any,
        retry_count: int = 2,
    ) -> None:
        strings = self._protocol_strings()
        request_id = self._reserve_request_id()
        self._api_call_async(
            lambda api_response: callback(
                api_response["data"].get("result")
                if isinstance(api_response, Mapping) and isinstance(api_response.get("data"), Mapping)
                else None
            ),
            cloud_rpc_path(strings, self._host),
            cloud_rpc_params(self._did, request_id, method, parameters),
            retry_count,
        )

    def send(
        self,
        method: str,
        parameters: Any,
        retry_count: int = 2,
        timeout: float = 20,
        *,
        deadline: float | None = None,
        redact_response: bool = False,
        on_dispatch: Callable[[], None] | None = None,
        raise_on_api_error: bool = False,
    ) -> Any:
        return self._run_serialized_operation(
            lambda: self._send_unlocked(
                method,
                parameters,
                retry_count,
                timeout,
                deadline=deadline,
                redact_response=redact_response,
                on_dispatch=on_dispatch,
                raise_on_api_error=raise_on_api_error,
            ),
            deadline=deadline,
        )

    def _send_unlocked(
        self,
        method: str,
        parameters: Any,
        retry_count: int = 2,
        timeout: float = 20,
        *,
        deadline: float | None = None,
        redact_response: bool = False,
        on_dispatch: Callable[[], None] | None = None,
        raise_on_api_error: bool = False,
    ) -> Any:
        strings = self._protocol_strings()
        request_id = self._reserve_request_id()
        api_response = self._api_call(
            cloud_rpc_path(strings, self._host),
            cloud_rpc_params(self._did, request_id, method, parameters),
            retry_count,
            timeout,
            deadline=deadline,
            redact_response=redact_response,
            on_dispatch=on_dispatch,
        )
        logged_response = _app_action_response_log_value(
            api_response,
            redact=redact_response,
        )
        _LOGGER.debug(
            "DreameMowerDreameHomeCloudProtocol.send api_response: %s",
            logged_response,
        )
        response_code = (
            api_response.get("code") if isinstance(api_response, Mapping) else None
        )
        if raise_on_api_error:
            if not isinstance(response_code, int) or isinstance(response_code, bool):
                raise DeviceException(
                    "Dreame cloud API returned an invalid response code."
                )
            if response_code != 0:
                raise DreameLawnMowerCloudAPIError(response_code)
        if isinstance(api_response, Mapping) and api_response.get("code") == 80001:
            # Seems to be a valid error message from the server which translates to:
            #   "The device may be offline and the command sending timed out."
            # While the time out was a return value from the server, implying that the
            # the server correctly handled the request.
            _LOGGER.debug(
                "DreameMowerDreameHomeCloudProtocol.send 80001, return none: %s",
                logged_response,
            )
            return None

        if (
            isinstance(api_response, Mapping)
            and api_response.get("code") == 0
            and api_response.get("success") is True
            and api_response.get("data") in ("", None)
        ):
            _LOGGER.debug(
                "DreameMowerDreameHomeCloudProtocol.send accepted without result: %s",
                logged_response,
            )
            return None

        if (
            api_response is None
            or not isinstance(api_response, Mapping)
            or "data" not in api_response
            or not isinstance(api_response["data"], Mapping)
            or "result" not in api_response["data"]
        ):
            _LOGGER.debug(
                "DreameMowerDreameHomeCloudProtocol.send failed: %s",
                logged_response,
            )
            return None
        return api_response["data"]["result"]

    def call_app_action(
        self,
        payload: Mapping[str, Any],
        siid: int = 2,
        aiid: int = 50,
        retry_count: int | None = None,
        timeout: float = 20,
        *,
        deadline: float | None = None,
        redact_response: bool = False,
        on_dispatch: Callable[[], None] | None = None,
        raise_on_api_error: bool = False,
    ) -> Any:
        """Call the mobile-app action bridge used by mower plugin commands."""
        if retry_count is None:
            retry_count = 2 if payload.get("m") == "g" else 0
        return self.send(
            "action",
            {
                "did": str(self._did),
                "siid": siid,
                "aiid": aiid,
                "in": [payload],
            },
            retry_count=retry_count,
            timeout=timeout,
            deadline=deadline,
            redact_response=redact_response,
            on_dispatch=on_dispatch,
            raise_on_api_error=raise_on_api_error,
        )

    def get_file(self, url: str, retry_count: int = 4) -> Any:
        retries = 0
        if not retry_count or retry_count < 0:
            retry_count = 0
        while retries < retry_count + 1:
            try:
                response = self._session.get(url, timeout=6)
            except Exception as ex:
                response = None
                _LOGGER.warning("Unable to get cloud file (%s)", type(ex).__name__)
            if response is not None and response.status_code == 200:
                return response.content
            retries = retries + 1
        return None

    def get_file_url(self, object_name: str = "") -> Any:
        strings = self._protocol_strings()
        api_response = self._api_call(
            f"{strings[23]}/{strings[39]}/{strings[56]}",
            {
                "did": str(self._did),
                "uid": str(self._uid),
                strings[35]: self._model,
                "filename": object_name[1:],
                strings[21]: self._country,
            },
        )
        if api_response is None or "data" not in api_response:
            return None

        return api_response["data"]

    def get_interim_file_url(
        self,
        object_name: str = "",
        retry_count: int = 2,
        timeout: float = 20,
        *,
        deadline: float | None = None,
        require_response: bool = False,
    ) -> Any:
        strings = self._protocol_strings()
        api_response = self._api_call(
            f"{strings[23]}/{strings[39]}/{strings[55]}",
            interim_file_params(
                strings, self._did, self._model, self._country, object_name,
            ),
            retry_count=retry_count,
            timeout=timeout,
            deadline=deadline,
        )
        return interim_file_result(api_response, require_response=require_response)

    def get_properties(
        self,
        keys: str,
        retry_count: int = 2,
        timeout: float = 20,
        *,
        deadline: float | None = None,
    ) -> Any:
        strings = self._protocol_strings()
        params = cloud_properties_params(self._did, keys)
        api_response = self._api_call(
            f"{strings[23]}/{strings[25]}/{strings[41]}",
            params,
            retry_count=retry_count,
            timeout=timeout,
            deadline=deadline,
        )
        if api_response is None or "data" not in api_response:
            return None

        return api_response["data"]

    def get_device_property(
        self,
        key: str | None,
        limit: int = 1,
        time_start: int | None = 0,
        time_end: int = 9999999999,
    ) -> Any:
        if key is None:
            raise ValueError("Property history key is required")
        return self.get_device_data(key, "prop", limit, time_start, time_end)

    def get_device_event(
        self,
        key: str,
        limit: int = 1,
        time_start: int | None = 0,
        time_end: int = 9999999999,
    ) -> Any:
        return self.get_device_data(key, "event", limit, time_start, time_end)

    def get_device_data(
        self,
        key: str,
        type: str,
        limit: int = 1,
        time_start: int | None = 0,
        time_end: int = 9999999999,
    ) -> Any:
        strings = self._protocol_strings()
        params = history_params(
            strings, self._uid, self._did, self._country,
            key, type, limit, time_start or 0,
        )
        api_response = self._api_call(
            f"{strings[23]}/{strings[25]}/{strings[43]}", params)
        return history_result(api_response, strings)

    def get_batch_device_datas(
        self,
        props: Sequence[str],
        *,
        timeout: float = 20,
        deadline: float | None = None,
    ) -> Any:
        strings = self._protocol_strings()
        api_response = self._api_call(
            f"{strings[23]}/{strings[26]}/{strings[44]}",
            cloud_batch_data_params(strings, self._did, props),
            timeout=timeout,
            deadline=deadline,
        )
        if api_response is None or "data" not in api_response:
            return None
        return api_response["data"]

    def set_batch_device_datas(self, props: Mapping[str, Any]) -> Any:
        strings = self._protocol_strings()
        api_response = self._api_call(
            f"{strings[23]}/{strings[26]}/{strings[45]}",
            {"did": self._did, strings[35]: props},
            retry_count=0,
        )
        if api_response is None or "result" not in api_response:
            return None
        return api_response["result"]

    def request(
        self,
        url: str,
        data: str | None,
        retry_count: int = 2,
        timeout: float = 20,
        *,
        deadline: float | None = None,
        redact_response: bool = False,
        on_dispatch: Callable[[], None] | None = None,
    ) -> Any:
        return self._run_serialized_operation(
            lambda: self._request_unlocked(
                url,
                data,
                retry_count,
                timeout,
                deadline=deadline,
                redact_response=redact_response,
                on_dispatch=on_dispatch,
            ),
            deadline=deadline,
        )

    def _request_unlocked(
        self,
        url: str,
        data: str | None,
        retry_count: int = 2,
        timeout: float = 20,
        *,
        deadline: float | None = None,
        redact_response: bool = False,
        on_dispatch: Callable[[], None] | None = None,
    ) -> Any:
        strings = self._protocol_strings()
        _LOGGER.debug(
            "DreameMowerDreameHomeCloudProtocol.request %s %s",
            url,
            _cloud_request_log_value(url, data),
        )

        retries = 0
        last_timeout: requests.exceptions.Timeout | None = None
        if not retry_count or retry_count < 0:
            retry_count = 0
        response_text = None
        while retries < retry_count + 1:
            try:
                if self._key_expire and time.time() > self._key_expire:
                    if deadline is None:
                        self.login()
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise requests.exceptions.Timeout(
                                "The cloud response timed out."
                            )
                        if not self.login(
                            timeout=min(timeout, remaining),
                            deadline=deadline,
                        ):
                            raise requests.exceptions.Timeout(
                                "The cloud login did not complete before "
                                "the response deadline."
                            )

                headers = cloud_headers(strings, self._country, self._ti)
                headers[strings[51]] = strings[52]
                if self._key is not None:
                    headers[strings[46]] = self._key

                request_options: dict[str, Any] = {
                    "headers": headers,
                    "data": data,
                    "timeout": timeout,
                }
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise requests.exceptions.Timeout(
                            "The cloud response timed out."
                        )
                    request_options["timeout"] = min(timeout, remaining)
                    request_options["stream"] = True
                post_options: dict[str, Any] = {"deadline": deadline}
                if on_dispatch is not None:
                    post_options["on_dispatch"] = on_dispatch
                response = _post_cloud_response(
                    self._session,
                    url,
                    request_options,
                    **post_options,
                    run_in_worker=not self._deadline_operation_runs_in_worker(),
                )
                if deadline is not None:
                    try:
                        response_text = _read_cloud_response_text_with_deadline(
                            response,
                            deadline=deadline,
                        )
                    finally:
                        response.close()
                else:
                    response_text = response.text
                last_timeout = None
                break
            except requests.exceptions.Timeout as err:
                retries = retries + 1
                response = None
                last_timeout = err
                if self._connected:
                    _LOGGER.debug(
                        "DreameMowerDreameHomeCloudProtocol.request: Read timed out. (read timeout=%s): %s",
                        timeout,
                        _cloud_request_log_value(url, data),
                    )
                self._sleep_before_request_retry(
                    retries,
                    retry_count,
                    deadline=deadline,
                )
            except Exception as ex:
                retries = retries + 1
                response = None
                last_timeout = None
                if self._connected:
                    _LOGGER.warning(
                        "Error while executing request (%s)", type(ex).__name__)
                self._sleep_before_request_retry(
                    retries,
                    retry_count,
                    deadline=deadline,
                )

        _LOGGER.debug(
            "DreameMowerDreameHomeCloudProtocol.request response: %s", response)
        if response is not None:
            if response.status_code == 200:
                if self._disconnect_is_pending():
                    return None
                self._fail_count = 0
                self._connected = True
                _LOGGER.debug(
                    "DreameMowerDreameHomeCloudProtocol.request response.text: %s",
                    _app_action_response_log_value(
                        _cloud_request_log_value(url, response_text),
                        redact=redact_response,
                    ),
                )
                return json.loads(response_text) if response_text is not None else None
            elif response.status_code == 401 and self._secondary_key:
                _LOGGER.debug("Execute api call failed: Token Expired")
                if deadline is None:
                    self.login()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        self.login(
                            timeout=min(timeout, remaining),
                            deadline=deadline,
                        )
            else:
                _LOGGER.warning(
                    "Execute api call failed with response: %s",
                    _app_action_response_log_value(
                        _cloud_request_log_value(url, response_text),
                        redact=redact_response,
                    ),
                )

        if self._fail_count == 5:
            self._connected = False
        else:
            self._fail_count = self._fail_count + 1
        if deadline is not None and last_timeout is not None:
            raise requests.exceptions.Timeout(
                "The cloud operation timed out."
            ) from last_timeout
        return None

    @staticmethod
    def _sleep_before_request_retry(
        retries: int,
        retry_count: int,
        *,
        deadline: float | None,
    ) -> None:
        """Back off read-only retries without exceeding a shared deadline."""
        if retries > retry_count:
            return
        delay = _READ_RETRY_DELAYS_SECONDS[
            min(retries - 1, len(_READ_RETRY_DELAYS_SECONDS) - 1)
        ]
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            delay = min(delay, remaining)
        sleep(delay)

    def get(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        retry_count: int = 2,
    ) -> Any:
        with self._operation_lock():
            if self._shutdown_is_requested():
                return None
            return self._get_unlocked(url, params, retry_count)

    def _get_unlocked(
        self,
        url: str,
        params: Mapping[str, Any] | None = None,
        retry_count: int = 2,
    ) -> Any:
        strings = self._protocol_strings()
        _LOGGER.debug("DreameMowerDreameHomeCloudProtocol.get %s %s", url, params)

        retries = 0
        if not retry_count or retry_count < 0:
            retry_count = 0
        while retries < retry_count + 1:
            timeout = 20
            try:
                if self._key_expire and time.time() > self._key_expire:
                    self.login()

                headers: dict[str, str] = {
                    "Accept": "*/*",
                    "Accept-Language": "en-US;q=0.8",
                    "Accept-Encoding": "gzip, deflate",
                    strings[47]: strings[3],
                    strings[49]: strings[5],
                    strings[50]: self._ti if self._ti else strings[6],
                    strings[51]: strings[52],
                }
                if self._key is not None:
                    headers[strings[46]] = self._key
                if self._country == "cn":
                    headers[strings[48]] = strings[4]

                response = self._session.get(
                    url,
                    headers=headers,
                    params=params,
                    timeout=timeout,
                )
                break
            except requests.exceptions.Timeout:
                retries = retries + 1
                response = None
                if self._connected:
                    _LOGGER.warning(
                        "DreameMowerDreameHomeCloudProtocol.get: Read timed out. "
                        "(read timeout=%s): %s",
                        timeout,
                        params,
                    )
            except Exception as ex:
                retries = retries + 1
                response = None
                if self._connected:
                    _LOGGER.warning("Error while executing get request (%s)", type(ex).__name__)

        if response is not None:
            if response.status_code == 200:
                if self._disconnect_is_pending():
                    return None
                self._fail_count = 0
                self._connected = True
                _LOGGER.debug(
                    "DreameMowerDreameHomeCloudProtocol.get response.text: %s",
                    response.text,
                )
                return json.loads(response.text)
            if response.status_code == 401 and self._secondary_key:
                _LOGGER.debug("Execute get request failed: Token Expired")
                self.login()
            else:
                _LOGGER.warning(
                    "Execute get request failed with response: %s", response.text)

        if self._fail_count == 5:
            self._connected = False
        else:
            self._fail_count = self._fail_count + 1
        return None

    def disconnect(self, timeout: float = _CLOUD_DISCONNECT_TIMEOUT_SECONDS) -> bool:
        self._shutdown_requested = True
        self._reconnect_timer_cancel()
        self._disconnect_pending = True
        deadline = time.monotonic() + max(0.0, timeout)
        try:
            with self._operation_lock_with_deadline(deadline):
                self._disconnect_unlocked()
        except requests.exceptions.Timeout:
            _LOGGER.warning(
                "Cloud disconnect skipped after waiting %.1f seconds for an "
                "active request to finish.",
                timeout,
            )
            self._connected = False
            self._logged_in = False
            self._message_callback = None
            self._connected_callback = None
            self._disconnect_mqtt_client()
            thread = getattr(self, "_thread", None)
            request_queue = getattr(self, "_queue", None)
            if thread and request_queue is not None:
                request_queue.stop()
            self._schedule_deferred_disconnect()
            return False
        return True

    def _disconnect_unlocked(self) -> None:
        try:
            self._session.close()
            self._connected = False
            self._logged_in = False
            self._disconnect_mqtt_client()
            if self._thread:
                self._queue.stop()
            self._message_callback = None
            self._connected_callback = None
        finally:
            self._disconnect_pending = False

    def _schedule_deferred_disconnect(self) -> None:
        """Finish session teardown after an active serialized request exits."""
        cleanup_thread = getattr(self, "_disconnect_cleanup_thread", None)
        if cleanup_thread is not None and cleanup_thread.is_alive():
            return
        cleanup_thread = Thread(
            target=self._complete_deferred_disconnect,
            name="dreame-cloud-disconnect",
            daemon=True,
        )
        self._disconnect_cleanup_thread = cleanup_thread
        cleanup_thread.start()

    def _complete_deferred_disconnect(self) -> None:
        """Acquire the transport lock and complete a pending disconnect."""
        with self._operation_lock():
            if self._disconnect_is_pending():
                self._disconnect_unlocked()

    def _disconnect_mqtt_client(self) -> None:
        client = self._client
        self._client = None
        self._client_connected = False
        self._client_connecting = False
        if client is None:
            return
        try:
            client.loop_stop()
        except Exception as ex:
            _LOGGER.debug("Failed to stop cloud MQTT loop (%s)", type(ex).__name__)
        try:
            client.disconnect()
        except Exception as ex:
            _LOGGER.debug("Failed to disconnect cloud MQTT client (%s)", type(ex).__name__)
