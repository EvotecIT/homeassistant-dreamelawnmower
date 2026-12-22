"""Shared Dreame cloud transport serialization contracts."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from threading import Event, RLock, Thread
from unittest.mock import Mock

import paho.mqtt.client as mqtt
import pytest
import requests

from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
    client_mqtt_connection,
    mqtt_event_loop,
    protocol,
    protocol_cloud,
)


@pytest.mark.parametrize(
    "external_loop,reconnect,managed,silent_first",
    [
        (False, False, False, False),
        (True, False, False, False),
        (True, True, False, False),
        (True, True, True, False),
        (True, False, True, False),
        (True, False, True, True),
    ],
)
def test_real_mqtt_connections_release_network_threads_on_shutdown(
    external_loop: bool,
    reconnect: bool,
    managed: bool,
    silent_first: bool,
    monkeypatch,
) -> None:
    """Repeated owned connections close on the wire and release Paho threads."""
    silent_state = managed and not reconnect and not silent_first
    if silent_state:
        monkeypatch.setattr(client_mqtt_connection, "MQTT_ACK_SECONDS", 0.5)
        monkeypatch.setattr(client_mqtt_connection, "MQTT_SILENCE_SECONDS", 0.8)
        monkeypatch.setattr(client_mqtt_connection, "MQTT_RECOVERY_SECONDS", 0.6)
    if silent_first:
        monkeypatch.setattr(
            "custom_components.dreame_lawn_mower.dreame_lawn_mower_client."
            "client_mqtt_connection.MQTT_CONNECT_TIMEOUT",
            0.8,
        )

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        disconnected: asyncio.Queue[None] = asyncio.Queue()
        handlers: set[asyncio.Task[None]] = set()
        drop_connection = reconnect
        ignore_connect = silent_first

        async def broker(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            nonlocal drop_connection
            nonlocal ignore_connect
            acknowledged_connection = False
            task = asyncio.current_task()
            handlers.add(task)
            try:
                while True:
                    kind = (await reader.readexactly(1))[0]
                    remaining = 0
                    multiplier = 1
                    while True:
                        byte = (await reader.readexactly(1))[0]
                        remaining += (byte & 127) * multiplier
                        if not byte & 128:
                            break
                        multiplier *= 128
                    payload = await reader.readexactly(remaining)
                    if kind == 0x10:
                        if ignore_connect:
                            ignore_connect = False
                            continue
                        writer.write(b"\x20\x02\x00\x00")
                        await writer.drain()
                        acknowledged_connection = True
                    elif kind == 0x82:
                        writer.write(b"\x90\x03" + payload[:2] + b"\x00")
                        await writer.drain()
                        if drop_connection:
                            drop_connection = False
                            return
                    elif kind == 0xE0:
                        if acknowledged_connection:
                            disconnected.put_nowait(None)
                        return
            except (asyncio.IncompleteReadError, ConnectionResetError):
                pass
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except ConnectionResetError:
                    # Windows can reset the intentionally unacknowledged socket.
                    if acknowledged_connection:
                        raise
                handlers.discard(task)

        server = await asyncio.start_server(broker, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            for cycle in range(3):
                connected = asyncio.Event()
                subscribed = asyncio.Event()
                connection_lost = asyncio.Event()
                client = (
                    mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
                    if hasattr(mqtt, "CallbackAPIVersion") else mqtt.Client()
                )

                mower = Mock(_closing=False)
                owner = (
                    client_mqtt_connection.NativeMqttConnection(mower)
                    if managed
                    else None
                )
                def on_connect(mqtt_client, *_, event=connected, owner=owner):
                    loop.call_soon_threadsafe(event.set)
                    if managed:
                        owner.subscribe(mqtt_client, "test/mower/state")

                client.on_connect = on_connect
                client.on_subscribe = lambda *_, event=subscribed: (
                    loop.call_soon_threadsafe(event.set)
                )
                client.on_disconnect = lambda *_, event=connection_lost: (
                    loop.call_soon_threadsafe(event.set)
                )
                cloud = object.__new__(
                    protocol_cloud.DreameMowerDreameHomeCloudProtocol
                )
                cloud._client = client
                cloud._client_connected = True
                cloud._client_connecting = True
                driver = (
                    mqtt_event_loop.MqttEventLoop(client)
                    if external_loop and not managed
                    else None
                )
                try:
                    if owner is not None:
                        owner.request(client, "127.0.0.1", port)
                    elif driver is not None:
                        await driver.async_connect("127.0.0.1", port)
                    else:
                        client.connect_async("127.0.0.1", port)
                        client.loop_start()
                    network_thread = client._thread
                    await asyncio.wait_for(connected.wait(), 5)
                    if not managed:
                        client.subscribe("test/mower/state")
                    await asyncio.wait_for(subscribed.wait(), 3)
                    if silent_state and cycle == 0:
                        assert owner.diagnostics()["subscription"] == "acknowledged"
                        subscribed.clear()
                        queued_at = time.monotonic()
                        owner.received(state=False, received_at=queued_at)
                        await asyncio.wait_for(subscribed.wait(), 2)
                        mower._device.schedule_update.assert_called_once_with(0, True)
                        assert owner.diagnostics()["resubscriptions"] == 1
                        assert owner.diagnostics()["reconnects"] == 0
                        # Completing an old state message after SUBACK must
                        # not postpone reconnecting this silent subscription.
                        owner.received(state=True, received_at=queued_at)
                        assert owner.diagnostics()["last_state_at"] is None
                        connected.clear()
                        subscribed.clear()
                        await asyncio.wait_for(disconnected.get(), 2)
                        await asyncio.wait_for(connected.wait(), 3)
                        await asyncio.wait_for(subscribed.wait(), 2)
                        status = owner.diagnostics()
                        assert status["last_recovery_reason"] == (
                            "silent_after_resubscribe"
                        )
                        assert status["reconnects"] == 1
                        assert status["last_message_at"] and not status["last_state_at"]
                        assert "test/mower" not in str(status)
                    if reconnect and cycle == 0:
                        await asyncio.wait_for(connection_lost.wait(), 3)
                        connected.clear()
                        subscribed.clear()
                        if not managed:
                            await driver.async_connect("127.0.0.1", port)
                        await asyncio.wait_for(connected.wait(), 3)
                        if not managed:
                            client.subscribe("test/mower/state")
                        await asyncio.wait_for(subscribed.wait(), 3)
                        assert client._thread is None
                    if owner is not None:
                        await owner.async_close()
                    elif driver is not None:
                        await driver.async_close()
                    else:
                        await asyncio.wait_for(
                            asyncio.to_thread(cloud._disconnect_mqtt_client), 3
                        )
                    await asyncio.wait_for(disconnected.get(), 3)
                    if external_loop:
                        assert network_thread is None
                    else:
                        assert network_thread is not None
                        assert not network_thread.is_alive()
                        assert cloud._client is None
                        assert not cloud._client_connected
                        assert not cloud._client_connecting
                finally:
                    if owner is not None:
                        await owner.async_close()
                    client.disconnect()
                    await asyncio.to_thread(client.loop_stop)
                    if driver is not None:
                        await driver.async_close()
            if handlers:
                await asyncio.gather(*handlers)

    asyncio.run(scenario())


@pytest.mark.parametrize("close_owner", [False, True])
def test_mqtt_cancelled_connection_drains_before_disconnecting(close_owner) -> None:
    async def scenario() -> None:
        started = Event()
        release = Event()
        finished = Event()
        client = Mock()

        def connect(*_):
            started.set()
            assert release.wait(3)
            finished.set()
            return mqtt.MQTT_ERR_SUCCESS

        client.connect.side_effect = connect
        driver = mqtt_event_loop.MqttEventLoop(client)
        task = asyncio.create_task(driver.async_connect("localhost", 1883))
        closing = None
        try:
            assert await asyncio.to_thread(started.wait, 3)
            if close_owner:
                closing = asyncio.create_task(driver.async_close())
                await asyncio.sleep(0)
            target = closing if closing is not None else task
            target.cancel()
            await asyncio.sleep(0)
            target.cancel()
            await asyncio.sleep(0)
            assert not target.done()
            client.disconnect.assert_not_called()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await target
            if closing is not None:
                with pytest.raises(RuntimeError, match="closed during"):
                    await task
            assert finished.is_set()
            client.disconnect.assert_called_once_with()
            with pytest.raises(RuntimeError, match="closed"):
                await driver.async_connect("localhost", 1883)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            if closing is not None:
                await asyncio.gather(closing, return_exceptions=True)
            await driver.async_close()

    asyncio.run(scenario())


@pytest.mark.parametrize("native_owner", [False, True])
def test_cloud_reconnect_timer_belongs_only_to_sync_path(monkeypatch, native_owner):
    cloud = protocol_cloud.DreameMowerDreameHomeCloudProtocol("user", "password")
    timer = Mock()
    monkeypatch.setattr(protocol_cloud, "Timer", timer)
    cloud._client_connected = True
    cloud._client_connecting = False
    cloud._connected = True
    cloud._set_client_key = Mock(return_value=False)
    cloud._native_mqtt_connection = Mock() if native_owner else None
    try:
        cloud._on_client_disconnect(Mock(), cloud, 1)
        assert cloud._client_connecting
        if native_owner:
            assert not cloud.connected
            timer.assert_not_called()
            assert cloud._reconnect_timer is None
        else:
            timer.assert_called_once_with(10, cloud._reconnect_timer_task)
            timer.return_value.start.assert_called_once_with()
    finally:
        cloud._session.close()



@pytest.mark.parametrize("host,path", [
    (None, "rpc/iot/command"), ("hub.example.invalid", "rpc-hub/iot/command"),
])
@pytest.mark.parametrize("callback_mode", [False, True])
def test_rpc_envelope_preserves_routing_and_request_identity(host, path, callback_mode):
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._host = host
    cloud._did = "42"
    cloud._id = 10
    cloud._strings = [""] * 53
    cloud._strings[37] = "rpc"
    cloud._strings[27] = "iot"
    cloud._strings[38] = "command"
    parameters = [{"did": "1", "siid": 2, "piid": 1}]
    result = [{"did": "1", "code": 0, "value": 3}]
    response = {"code": 0, "data": {"result": result}}
    cloud._api_call = Mock(return_value=response)
    cloud._api_call_async = Mock()
    callback = Mock()
    if callback_mode:
        cloud.send_async(callback, "get_properties", parameters, retry_count=1)
        args = cloud._api_call_async.call_args.args
        args[0](response)
        callback.assert_called_once_with(result)
        route, payload, retries = args[1:]
        expected_id = 11
    else:
        assert cloud.send("get_properties", parameters, retry_count=1) == result
        route, payload, retries = cloud._api_call.call_args.args[:3]
        expected_id = 11
    assert route == path
    assert retries == 1
    assert payload == {
        "did": "42", "id": expected_id,
        "data": {
            "did": "42", "id": expected_id,
            "method": "get_properties", "params": parameters,
        },
    }
    assert cloud._id == 11


def test_mixed_callback_native_and_sync_rpcs_never_reuse_request_ids():
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._request_lock = RLock()
    cloud._id = 10
    cloud._host = None
    cloud._did = "42"
    cloud._strings = [f"part{index}" for index in range(53)]
    ids = []
    def queue_callback(callback, path, payload, retry):
        ids.append(payload["id"])

    cloud._api_call_async = queue_callback
    cloud._api_call = lambda path, payload, *args, **kwargs: ids.append(payload["id"])

    async def scenario():
        cloud.send_async(lambda result: None, "get_properties", [])
        async with cloud.async_rpc_operation(deadline=time.monotonic() + 1) as rid:
            ids.append(rid)
        cloud.send("get_properties", [])
        cloud.send_async(lambda result: None, "get_properties", [])

    asyncio.run(scenario())
    assert ids == [11, 12, 13, 14]


def test_native_rpc_serializes_tasks_and_legacy_threads_and_releases_on_cancel():
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._request_lock = RLock()
    cloud._id = 10
    legacy_entered = Event()
    ids = []

    def legacy():
        with cloud._operation_lock():
            ids.append(cloud._reserve_request_id())
            legacy_entered.set()

    async def scenario():
        entered = asyncio.Event()
        second_entered = asyncio.Event()

        async def first():
            async with cloud.async_rpc_operation(deadline=time.monotonic() + 2) as rid:
                ids.append(rid)
                entered.set()
                await asyncio.Future()

        async def second():
            async with cloud.async_rpc_operation(deadline=time.monotonic() + 2) as rid:
                ids.append(rid)
                second_entered.set()

        task = asyncio.create_task(first())
        await entered.wait()
        thread = Thread(target=legacy)
        thread.start()
        next_task = asyncio.create_task(second())
        try:
            await asyncio.sleep(0.03)
            assert not legacy_entered.is_set()
            assert not second_entered.is_set()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(next_task, 2)
        await asyncio.to_thread(thread.join, 2)
        assert not thread.is_alive()
        assert task.cancelled()

    asyncio.run(scenario())
    assert legacy_entered.is_set()
    assert sorted(ids) == [11, 12, 13]


def test_native_rpc_lock_wait_has_deadline_without_consuming_id():
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._request_lock = RLock()
    cloud._id = 10
    entered = Event()
    release = Event()

    def legacy():
        with cloud._operation_lock():
            entered.set()
            release.wait(2)

    async def scenario():
        with pytest.raises(
            protocol_cloud.DreameLawnMowerConnectionError, match="timed out",
        ):
            async with cloud.async_rpc_operation(deadline=time.monotonic() + 0.03):
                pytest.fail("Legacy operation still owns the request lock")
        assert cloud._id == 10

    thread = Thread(target=legacy)
    thread.start()
    assert entered.wait(1)
    try:
        asyncio.run(scenario())
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive()


def test_cloud_request_lock_serializes_app_and_device_operations() -> None:
    """Different cloud entry points must not race one session or request id."""
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._request_lock = RLock()
    request_started = Event()
    release_request = Event()
    send_started = Event()

    def request_unlocked(*_args, **_kwargs) -> str:
        request_started.set()
        assert release_request.wait(timeout=1)
        return "request"

    def send_unlocked(*_args, **_kwargs) -> str:
        send_started.set()
        return "send"

    cloud._request_unlocked = request_unlocked
    cloud._send_unlocked = send_unlocked
    results: list[str] = []
    request_thread = Thread(
        target=lambda: results.append(cloud.request("https://example.invalid", None))
    )
    send_thread = Thread(
        target=lambda: results.append(cloud.send("get_properties", []))
    )

    request_thread.start()
    assert request_started.wait(timeout=1)
    send_thread.start()
    assert not send_started.wait(timeout=0.05)

    release_request.set()
    request_thread.join(timeout=1)
    send_thread.join(timeout=1)

    assert not request_thread.is_alive()
    assert not send_thread.is_alive()
    assert send_started.is_set()
    assert sorted(results) == ["request", "send"]


def test_cloud_request_deadline_includes_waiting_for_shared_lock() -> None:
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._request_lock = RLock()
    cloud._request_unlocked = lambda *_args, **_kwargs: "unexpected"
    errors: list[Exception] = []

    cloud._request_lock.acquire()
    try:
        request_thread = Thread(
            target=lambda: _capture_request_error(
                cloud,
                deadline=time.monotonic() + 0.05,
                errors=errors,
            )
        )
        request_thread.start()
        request_thread.join(timeout=0.5)
    finally:
        cloud._request_lock.release()

    assert not request_thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], requests.exceptions.Timeout)


def test_deadline_worker_keeps_serialization_until_transport_exits() -> None:
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._request_lock = RLock()
    transport_started = Event()
    release_transport = Event()
    follower_started = Event()
    errors: list[Exception] = []

    def slow_transport() -> str:
        transport_started.set()
        assert release_transport.wait(timeout=1)
        return "late"

    caller = Thread(
        target=lambda: _capture_serialized_operation_error(
            cloud,
            slow_transport,
            deadline=time.monotonic() + 0.05,
            errors=errors,
        )
    )
    caller.start()
    assert transport_started.wait(timeout=1)
    caller.join(timeout=0.5)

    assert not caller.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], requests.exceptions.Timeout)

    follower = Thread(
        target=lambda: cloud._run_serialized_operation(
            lambda: follower_started.set(),
            deadline=None,
        )
    )
    follower.start()
    assert not follower_started.wait(timeout=0.05)

    release_transport.set()
    follower.join(timeout=1)

    assert not follower.is_alive()
    assert follower_started.is_set()


def test_cloud_disconnect_does_not_wait_forever_for_deadline_worker() -> None:
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._request_lock = RLock()
    cloud._connected = True
    cloud._logged_in = True
    cloud._message_callback = object()
    cloud._connected_callback = object()
    cloud._session = Mock()
    cloud._thread = None
    mqtt_client = Mock()
    cloud._client = mqtt_client
    cloud._client_connected = True
    cloud._client_connecting = True
    reconnect_timer = Mock()
    cloud._reconnect_timer = reconnect_timer
    lock_held = Event()
    release_lock = Event()

    def hold_lock() -> None:
        with cloud._request_lock:
            lock_held.set()
            assert release_lock.wait(timeout=1)

    worker = Thread(target=hold_lock)
    worker.start()
    assert lock_held.wait(timeout=1)

    started = time.monotonic()
    disconnected = cloud.disconnect(timeout=0.05)
    elapsed = time.monotonic() - started
    release_lock.set()
    worker.join(timeout=1)
    cloud._disconnect_cleanup_thread.join(timeout=1)

    assert disconnected is False
    assert elapsed < 0.5
    assert not cloud._disconnect_cleanup_thread.is_alive()
    cloud._session.close.assert_called_once_with()
    assert cloud._connected is False
    assert cloud._logged_in is False
    assert cloud._message_callback is None
    assert cloud._connected_callback is None
    assert cloud._client is None
    assert cloud._client_connected is False
    assert cloud._client_connecting is False
    reconnect_timer.cancel.assert_called_once_with()
    assert cloud._reconnect_timer is None
    mqtt_client.loop_stop.assert_called_once_with()
    mqtt_client.disconnect.assert_called_once_with()


def test_cloud_disconnect_callback_does_not_rearm_during_shutdown() -> None:
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._shutdown_requested = True
    cloud._reconnect_timer = None
    cloud._client_connected = True
    cloud._client_connecting = True

    protocol_cloud.DreameMowerDreameHomeCloudProtocol._on_client_disconnect(
        Mock(),
        cloud,
        1,
    )

    assert cloud._reconnect_timer is None
    assert cloud._client_connected is False
    assert cloud._client_connecting is False


def test_late_deadline_worker_cannot_restore_state_after_disconnect() -> None:
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._request_lock = RLock()
    cloud._session = Mock()
    cloud._connected = True
    cloud._logged_in = True
    cloud._message_callback = object()
    cloud._connected_callback = object()
    cloud._client = None
    cloud._client_connected = False
    cloud._client_connecting = False
    cloud._thread = None
    operation_started = Event()
    release_operation = Event()
    errors: list[Exception] = []

    def late_operation() -> None:
        operation_started.set()
        assert release_operation.wait(timeout=1)
        if not cloud._disconnect_is_pending():
            cloud._connected = True
            cloud._logged_in = True

    caller = Thread(
        target=lambda: _capture_serialized_operation_error(
            cloud,
            late_operation,
            deadline=time.monotonic() + 0.05,
            errors=errors,
        )
    )
    caller.start()
    assert operation_started.wait(timeout=1)
    caller.join(timeout=0.5)

    disconnected = cloud.disconnect(timeout=0.05)
    release_operation.set()
    cloud._disconnect_cleanup_thread.join(timeout=1)

    assert disconnected is False
    assert len(errors) == 1
    assert isinstance(errors[0], requests.exceptions.Timeout)
    assert cloud._connected is False
    assert cloud._logged_in is False
    assert cloud._session.close.call_count == 1
    assert cloud._disconnect_pending is False


def test_queued_operation_cannot_restart_cloud_after_disconnect() -> None:
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._request_lock = RLock()
    cloud._session = Mock()
    cloud._connected = True
    cloud._logged_in = True
    cloud._message_callback = object()
    cloud._connected_callback = object()
    cloud._client = None
    cloud._client_connected = False
    cloud._client_connecting = False
    cloud._thread = None
    operation_started = Event()

    cloud._request_lock.acquire()
    queued = Thread(
        target=lambda: cloud._run_serialized_operation(
            lambda: operation_started.set(),
            deadline=None,
        )
    )
    queued.start()
    try:
        assert cloud.disconnect(timeout=0.05) is True
    finally:
        cloud._request_lock.release()
    queued.join(timeout=1)

    assert not queued.is_alive()
    assert not operation_started.is_set()
    assert cloud._shutdown_requested is True
    assert cloud._disconnect_pending is False
    assert cloud._connected is False
    assert cloud._logged_in is False


def test_protocol_disconnects_aliased_cloud_only_once() -> None:
    mower_protocol = object.__new__(protocol.DreameMowerProtocol)
    cloud = Mock()
    mower_protocol.cloud = cloud
    mower_protocol.device_cloud = cloud
    mower_protocol._connected = True

    mower_protocol.disconnect()

    cloud.disconnect.assert_called_once_with()
    assert mower_protocol._connected is False


def test_optional_cloud_timeout_details_are_debug_only(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._key_expire = 0
    cloud._country = "eu"
    cloud._strings = [f"header-{index}" for index in range(53)]
    cloud._ti = ""
    cloud._key = "key"
    cloud._session = Mock()
    cloud._connected = True
    cloud._fail_count = 0
    cloud._deadline_operation_runs_in_worker = lambda: False
    monkeypatch.setattr(
        protocol_cloud,
        "_post_cloud_response",
        Mock(side_effect=requests.exceptions.Timeout),
    )

    with caplog.at_level(logging.DEBUG, logger=protocol_cloud.__name__):
        result = cloud._request_unlocked(
            "https://example.invalid",
            {"data": "optional"},
            retry_count=0,
            timeout=0.01,
        )

    assert result is None
    warning_records = [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]
    assert not warning_records
    assert "Read timed out" in caplog.text


def test_missing_optional_cloud_response_is_debug_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._host = ""
    cloud._did = "device-1"
    cloud._id = 1
    cloud._strings = [f"value-{index}" for index in range(53)]
    cloud._api_call = Mock(return_value=None)

    with caplog.at_level(logging.DEBUG, logger=protocol_cloud.__name__):
        result = cloud._send_unlocked("action", [])

    assert result is None
    warning_records = [
        record for record in caplog.records if record.levelno >= logging.WARNING
    ]
    assert not warning_records
    assert "send failed" in caplog.text


def _capture_request_error(
    cloud: protocol_cloud.DreameMowerDreameHomeCloudProtocol,
    *,
    deadline: float,
    errors: list[Exception],
) -> None:
    try:
        cloud.request("https://example.invalid", None, deadline=deadline)
    except Exception as err:  # noqa: BLE001 - thread forwards the observed failure
        errors.append(err)


def _capture_serialized_operation_error(
    cloud: protocol_cloud.DreameMowerDreameHomeCloudProtocol,
    operation: Callable[[], object],
    *,
    deadline: float,
    errors: list[Exception],
) -> None:
    try:
        cloud._run_serialized_operation(operation, deadline=deadline)
    except Exception as err:  # noqa: BLE001 - thread forwards the observed failure
        errors.append(err)


def test_app_action_retries_reads_but_dispatches_mutations_once() -> None:
    cloud = object.__new__(protocol_cloud.DreameMowerDreameHomeCloudProtocol)
    cloud._did = "device-1"
    calls: list[tuple[str, int]] = []

    def send(
        method: str,
        parameters: object,
        retry_count: int,
        **_kwargs: object,
    ) -> object:
        calls.append((method, retry_count))
        return {"r": 0}

    cloud.send = send

    cloud.call_app_action({"m": "g", "t": "MAPL"})
    cloud.call_app_action({"m": "s", "t": "CFG", "d": {"value": 1}})
    cloud.call_app_action({"m": "a", "o": 10, "d": {"idx": 0}})

    assert calls == [
        ("action", 2),
        ("action", 0),
        ("action", 0),
    ]
