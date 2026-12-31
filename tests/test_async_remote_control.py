"""Native remote-control properties retain safety and non-replayed dispatch."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession, web

from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
    DreameLawnMowerClient,
    DreameLawnMowerDescriptor,
    client_mqtt_messages,
    client_remote_control,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.device import (
    DreameMowerDevice,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.device_property_read import (  # noqa: E501
    record_response_heartbeat,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.device_types import (
    DreameMowerChargingStatus,
    DreameMowerProperty,
    DreameMowerState,
    DreameMowerStateOld,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.exceptions import (
    RemoteControlStateEvidenceError,
)

from .test_async_app_commands import client_for
from .test_async_cloud_session import (
    OPTIONS,
    DreameLawnMowerConnectionError,
    cloud_strings,
    login_response,
    server,
)


@pytest.mark.parametrize("case", [
    "paused", "repeat", "legacy_repeat", "unsupported_optional_properties",
    "preflight_live_poll", "fresh_mqtt",
    "preflight", "preflight_missing_error", "preflight_navigation",
    "heartbeat_clear", "heartbeat_clear_mqtt", "heartbeat_after_retry",
    "heartbeat_stale_error", "heartbeat_fault", "heartbeat_unknown_byte",
    "heartbeat_failed_error", "heartbeat_newer_fault", "preflight_heartbeat",
    "heartbeat_null_error", "heartbeat_fault_clear_error",
    "heartbeat_refused_drive", "heartbeat_reconnect",
    "heartbeat_repeated_fault_during_login",
    "task_flags_heartbeat_fault_during_login",
    "heartbeat_polled_fault_during_login", "heartbeat_explicit_fault",
    "retry_clear", "retry_fault", "retry_newer_fault", "task_flags_missing_error",
    "duplicate_error", "failed_error", "retry_null",
    "retry_flags_low", "retry_flags_charging", "retry_flags_returning",
    "retry_flags_docked",
    "stale_mqtt", "fault", "missing_error", "newer_fault",
    "low_battery", "low_battery_row",
    "newer_low_battery", "fault_during_login", "battery_poll_during_login",
    "queued_fault_during_login", "handoff_fault_during_login", "fault_while_connecting",
    "task_change_during_login", "task_flags_fault_during_login", "task_flags",
    "task_flags_failed_charging_during_login",
    "task_flags_failed_charging_after_clock_shift",
    "queued_task_before_read", "task_flags_queued_task_before_read",
    "charging", "cached_charging", "charging_poll_during_login",
    "fresh_not_charging", "newer_docked",
    "returning", "other_model", "stop",
])
def test_lidax_manual_drive_requires_fresh_safe_state(monkeypatch, case):
    strings = cloud_strings("mova")
    heartbeat = [0xCE] + [0] * 19 + [0xCE]
    heartbeat[11:15] = [79, 1, 0xFF, 0x84]
    if case == "retry_clear":
        # LiDAX Ultra 1200 outside the station, as reported in #338.
        heartbeat[11:20] = [98, 1, 255, 132, 0, 252, 218, 127, 0]
    if "heartbeat" in case:
        # LiDAX Ultra 1200 on 4.3.6_0567, which never answers a 2.2 read (#338).
        heartbeat = [206, *[0] * 9, 128, 95, 1, 255, 132, 0, 252, 211, 127, 0, 206]
    if case in {"heartbeat_fault", "heartbeat_fault_clear_error"}:
        # The same mower while its emergency stop was pressed.
        heartbeat = [
            206, 0, 0, 128, *[0] * 6, 128, 94, 1, 255, 164, 0, 252, 201, 127, 0, 206,
        ]
    elif case == "heartbeat_unknown_byte":
        heartbeat[19] = 1
    if case == "charging":
        heartbeat[11] += 128
    elif case == "low_battery":
        heartbeat[11] = 19
    reads = 0
    writes = []
    device = None
    mqtt_owner = None
    release_mqtt = None
    task_queued_before_read = case.endswith("queued_task_before_read")
    delayed_updates = {
        "fault_during_login", "battery_poll_during_login",
        "queued_fault_during_login", "handoff_fault_during_login",
        "charging_poll_during_login", "task_change_during_login",
        "task_flags_fault_during_login",
        "task_flags_failed_charging_during_login",
        "task_flags_failed_charging_after_clock_shift",
        "queued_task_before_read", "task_flags_queued_task_before_read",
        "heartbeat_repeated_fault_during_login",
        "task_flags_heartbeat_fault_during_login",
        "heartbeat_polled_fault_during_login",
    }
    stale_error = case in {
        "heartbeat_stale_error", "preflight_heartbeat", "heartbeat_refused_drive",
        "heartbeat_reconnect", "heartbeat_explicit_fault",
        "heartbeat_repeated_fault_during_login",
    }
    during_retry = {
        "retry_flags_low": (3, 1, 10),
        "retry_flags_charging": (3, 2, DreameMowerChargingStatus.CHARGING),
        "retry_flags_returning": (2, 1, DreameMowerState.RETURNING),
        "retry_flags_docked": (1, 1, [*heartbeat[:11], 207, *heartbeat[12:]]),
    }
    task_flags = (
        case.startswith("task_flags") or case in during_retry
        or case == "preflight_navigation"
    )
    # A readable heartbeat would answer the fault question without a retry.
    unanswered = case.startswith("retry_") or case.endswith("missing_error")
    retry = unanswered or case in {"heartbeat_after_retry", "heartbeat_unknown_byte"}
    no_heartbeat_row = unanswered or case in {
        "fresh_mqtt", "stale_mqtt", "heartbeat_clear_mqtt", "heartbeat_after_retry",
    }
    pending_cases = {"queued_fault_during_login", "handoff_fault_during_login"}
    changed_cases = delayed_updates | {"cached_charging", "fault_while_connecting"}

    async def publish(siid, piid, value):
        await asyncio.to_thread(device._message_callback, {
            "method": "properties_changed",
            "params": [{"siid": siid, "piid": piid, "value": value}],
        })

    async def handler(request):
        nonlocal reads
        if request.path == strings[17]:
            if reads:
                if task_queued_before_read:
                    release_mqtt.set()
                    assert mqtt_owner._task is not None
                    await asyncio.wait_for(mqtt_owner._task, 2)
                elif case == "battery_poll_during_login":
                    await asyncio.to_thread(device._handle_properties, [
                        {"did": str(DreameMowerProperty.BATTERY_LEVEL.value),
                         "siid": 3, "piid": 1, "code": 0, "value": 19},
                    ])
                elif case == "charging_poll_during_login":
                    await asyncio.to_thread(device._handle_properties, [
                        {"did": str(DreameMowerProperty.CHARGING_STATUS.value),
                         "siid": 3, "piid": 2, "code": 0,
                         "value": DreameMowerChargingStatus.CHARGING},
                    ])
                elif case == "heartbeat_repeated_fault_during_login":
                    await publish(2, 2, 73)
                elif case == "heartbeat_polled_fault_during_login":
                    record_response_heartbeat(device, [{
                        "siid": 1, "piid": 1, "code": 0,
                        "value": [*heartbeat[:3], 128, *heartbeat[4:]],
                    }, {"siid": 2, "piid": 2, "code": 0, "value": -1}],
                    time.monotonic())
                elif case == "task_flags_heartbeat_fault_during_login":
                    await publish(1, 1, [*heartbeat[:3], 128, *heartbeat[4:]])
                elif case == "task_change_during_login":
                    await publish(4, 7, 5)
                elif case.startswith("task_flags_failed_charging"):
                    with monkeypatch.context() as mqtt_clock:
                        if case.endswith("clock_shift"):
                            earlier = time.time() - 60
                            mqtt_clock.setattr(time, "time", lambda: earlier)
                        await asyncio.to_thread(device._message_callback, {
                            "method": "properties_changed",
                            "params": [{"siid": 3, "piid": 2, "code": -4004}],
                        })
                else:
                    await publish(2, 2, 55)
            return web.json_response(login_response(strings))
        body = (await request.json())["data"]
        if body["method"] == "get_properties":
            reads += 1
            values = {
                (2, 1): {
                    "retry_clear": DreameMowerState.IDLE,
                    "repeat": DreameMowerState.REMOTE_CONTROL,
                    "legacy_repeat": DreameMowerStateOld.REMOTE_CONTROL,
                    "returning": DreameMowerState.RETURNING,
                    "heartbeat_refused_drive": DreameMowerState.RETURNING,
                }.get(case, DreameMowerState.PAUSED),
                (2, 2): {
                    "fault": 55, "heartbeat_explicit_fault": 73,
                }.get(case, -1),
            }
            if case == "preflight_navigation":
                values[2, 1] = DreameMowerState.ERROR
                values[2, 2] = 1
            if reads == 2:
                assert [(r["siid"], r["piid"]) for r in body["params"]] == [(2, 2)]
                if case in during_retry:
                    await publish(*during_retry[case])
                if case in {"retry_clear", "retry_null", "heartbeat_after_retry"}:
                    await publish(1, 1, heartbeat)
                if case == "retry_fault":
                    values[2, 2] = 55
                if case == "retry_newer_fault":
                    await publish(2, 2, 55)
            elif case in {"retry_null", "heartbeat_null_error"}:
                values[2, 2] = None
            if case == "heartbeat_reconnect":
                await asyncio.to_thread(device._apply_connected_callback)
            if case == "heartbeat_newer_fault":
                await publish(2, 2, 55)
            if case.endswith("missing_error") or (
                "heartbeat" in case and case not in {
                    "heartbeat_failed_error", "heartbeat_null_error",
                    "heartbeat_fault_clear_error", "heartbeat_explicit_fault",
                }
            ) or (
                reads == 1 and case.startswith("retry_") and case != "retry_null"
            ):
                del values[2, 2]
            if case in during_retry:
                values[3, 1] = 90
                values[3, 2] = DreameMowerChargingStatus.NOT_CHARGING
            if case == "fresh_not_charging":
                values[3, 2] = DreameMowerChargingStatus.NOT_CHARGING
            if case == "low_battery_row":
                assert any(
                    (row["siid"], row["piid"]) == (3, 1) for row in body["params"]
                )
                values[3, 1] = 19
            if not no_heartbeat_row:
                values[1, 1] = heartbeat
            if task_flags:
                values.update({(4, 1): 0, (4, 7): 0, (4, 17): 0})
            rows = [
                {**row, "code": 0, "value": values[key]}
                for row in body["params"]
                if (key := (row["siid"], row["piid"])) in values
            ]
            if case in {
                "duplicate_error", "failed_error", "heartbeat_failed_error",
            }:
                error_row = next(r for r in rows if (r["siid"], r["piid"]) == (2, 2))
                if case == "duplicate_error":
                    rows.append(error_row.copy())
                else:
                    error_row["code"] = -4004
            if case in {"fresh_mqtt", "heartbeat_clear_mqtt"}:
                await publish(1, 1, heartbeat)
            elif case == "newer_fault":
                await publish(2, 2, 55)
            elif case == "newer_low_battery":
                await publish(3, 1, 19)
            elif case == "newer_docked":
                docked_heartbeat = heartbeat.copy()
                docked_heartbeat[12:15] = [5, 36, 0]
                await publish(1, 1, docked_heartbeat)
            elif case == "unsupported_optional_properties":
                rows.extend(
                    {**row, "code": -4004} for row in body["params"]
                    if (row["siid"], row["piid"]) in {(3, 1), (3, 2)}
                )
        else:
            if body["method"] == "action":
                writes.append(body)
            assert body["method"] == "set_properties"
            writes.extend(body["params"])
            rows = [{"code": 0}]
        return web.json_response({"code": 0, "data": {"result": rows}})

    async def scenario():
        nonlocal device, mqtt_owner, release_mqtt
        release_mqtt = asyncio.Event()
        deferred = []
        for attr in ("cloud_connected", "device_connected"):
            monkeypatch.setattr(DreameMowerDevice, attr, property(lambda _: True))
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": "mova"},
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden",
                    model=("mova.mower.g2529c" if case in {
                        "other_model", "preflight_navigation"}
                           else "mova.mower.g2529d"),
                    display_model="LiDAX Ultra", account_type="mova", country="eu",
                ), session=session,
            )
            device = client._ensure_device()
            device._protocol.cloud._host = "host"
            device._ready = True
            device.available = True
            device._last_settings_request = time.time()
            device.data[DreameMowerProperty.STATE.value] = DreameMowerState.PAUSED
            if case == "heartbeat_null_error":
                device.data[DreameMowerProperty.ERROR.value] = -1
            if case in {"cached_charging", "fresh_not_charging"}:
                device.data[DreameMowerProperty.CHARGING_STATUS.value] = (
                    DreameMowerChargingStatus.CHARGING
                )
            elif case == "charging_poll_during_login":
                device.data[DreameMowerProperty.CHARGING_STATUS.value] = (
                    DreameMowerChargingStatus.NOT_CHARGING
                )
            monkeypatch.setattr(device, "schedule_update", lambda *_: None)
            if case in delayed_updates:
                update = client._async_update_device

                async def refresh_then_expire_cloud_login(**kwargs):
                    result = await update(**kwargs)
                    client._async_cloud._token = None
                    return result

                monkeypatch.setattr(
                    client, "_async_update_device", refresh_then_expire_cloud_login,
                )
            if case in pending_cases or task_queued_before_read:
                owner = client_mqtt_messages.NativeMqttMessages(client, device)
                mqtt_owner = owner
                device._native_message_receiver = owner.request
                device._native_drive_telemetry_pending = owner.drive_telemetry_pending
                consume = owner._consume

                async def hold_pending_messages():
                    await release_mqtt.wait()
                    await consume()

                monkeypatch.setattr(owner, "_consume", hold_pending_messages)
                if case == "handoff_fault_during_login":
                    monkeypatch.setattr(owner, "_dispatch", deferred.append)
            if case == "fault_while_connecting":
                connector = session.connector
                connect = connector.connect

                async def connect_after_fault(*args, **kwargs):
                    if reads:
                        await publish(2, 2, 55)
                    return await connect(*args, **kwargs)

                monkeypatch.setattr(connector, "connect", connect_after_fault)
            try:
                if case == "stale_mqtt":
                    await publish(1, 1, heartbeat)
                elif stale_error:
                    # Announced a day earlier and never followed by a clear 2.2.
                    device.info = SimpleNamespace(model="mova.mower.g2529d", raw={})
                    await publish(2, 2, 73)
                elif task_queued_before_read:
                    await publish(4, 7, 5)
                if case.startswith("preflight"):
                    if case == "preflight_navigation":
                        device.data[DreameMowerProperty.ERROR.value] = -1
                        device.status.go_to_zone = SimpleNamespace(
                            stop=True, cleaning_mode=None,
                        )
                    callback = (lambda _: pytest.fail("Consumed pending callback"), 1)
                    device._pending_property_callbacks = [callback]
                    before = device.data.copy()
                    if case == "preflight_live_poll":
                        update = client_remote_control.async_update_device

                        async def poll_after_projection(*args, **kwargs):
                            projected = await update(*args, **kwargs)
                            with device._state_lock:
                                device.data[DreameMowerProperty.BATTERY_LEVEL.value] = 5
                            return projected

                        monkeypatch.setattr(
                            client_remote_control, "async_update_device",
                            poll_after_projection,
                        )
                        before[DreameMowerProperty.BATTERY_LEVEL.value] = 5
                    report = await client.async_remote_control_preflight()
                    assert device._pending_property_callbacks == [callback]
                    assert device.data == before
                    device._pending_property_callbacks = []
                    assert report == client.last_drive_check
                    assert report["check_only"] and not report["dispatched"]
                    assert not writes and not device._remote_control
                    if case == "preflight_navigation":
                        assert report["preflight"] == "blocked"
                        assert device.status.go_to_zone.stop
                        assert reads == 1
                    elif case == "preflight_live_poll":
                        assert report["preflight"] == "blocked"
                        assert "telemetry changed" in report["reason"]
                        assert reads == 1
                    elif case in {"preflight", "preflight_heartbeat"}:
                        assert report["preflight"] == "passed"
                        assert report["fault_evidence"] == "clear"
                        assert reads == 1
                    else:
                        assert report["preflight"] == "blocked"
                        assert report["blocking_property"] == "2.2"
                        assert reads == 2
                    return
                velocity = 0 if case == "stop" else 100
                move = client.async_remote_control_move_step(
                    velocity=velocity, prompt=False,
                )
                if case in {
                    "paused", "repeat", "legacy_repeat", "fresh_mqtt", "stop",
                    "unsupported_optional_properties", "fresh_not_charging",
                    "task_flags", "retry_clear", "retry_null",
                    "heartbeat_clear", "heartbeat_clear_mqtt",
                    "heartbeat_after_retry", "heartbeat_stale_error",
                    "heartbeat_null_error",
                }:
                    assert await move == [{"code": 0}]
                    command, = writes
                    assert (command["siid"], command["piid"]) == (4, 15)
                    assert json.loads(command["value"])["spdv"] == velocity
                else:
                    error_type: type[DreameLawnMowerConnectionError] = (
                        RemoteControlStateEvidenceError
                    )
                    if case in pending_cases:
                        error = "New mower telemetry is pending"
                    elif case in changed_cases:
                        error = "Mower safety evidence changed"
                    elif case.endswith("missing_error"):
                        error = "Fresh mower fault status.*no reply"
                    elif case == "duplicate_error":
                        error = "Fresh mower fault status.*duplicate replies"
                    elif case in {"heartbeat_fault", "heartbeat_fault_clear_error"}:
                        error = r"did not permit.*1\.1, 23 emergency_stop_pressed"
                    elif case == "heartbeat_unknown_byte":
                        error = "Fresh mower fault status.*no reply"
                    elif case in {"failed_error", "heartbeat_failed_error"}:
                        error = "Fresh mower fault status.*result code -4004"
                    elif case in {"fault", "retry_fault"}:
                        error = "Fresh mower fault status did not permit manual drive"
                    elif case == "low_battery_row":
                        error = "Fresh mower battery level did not permit manual drive"
                    else:
                        error = "Fresh"
                        if case == "other_model":
                            error_type = DreameLawnMowerConnectionError
                    verdicts = []
                    if case == "heartbeat_refused_drive":
                        monkeypatch.setattr(device, "_property_changed", lambda: (
                            verdicts.append(device._cached_fault_cleared())
                        ))
                    with pytest.raises(error_type, match=error):
                        await move
                    if case in {"heartbeat_reconnect", "heartbeat_explicit_fault"}:
                        # The frame is from an old connection, or 2.2 contradicts it.
                        assert not device._cached_fault_cleared()
                    # A refused drive still publishes that the old fault cleared.
                    assert verdicts[-1:] == [True] * (case == "heartbeat_refused_drive")
                    assert not writes
                    assert not device._remote_control
                assert reads == (0 if case == "stop" else 1 + int(retry))
                assert bool(getattr(device, "_fresh_task_state", None)) == (
                    task_flags and case != "task_flags_missing_error"
                    and case not in during_retry
                )
            finally:
                for enqueue in deferred:
                    enqueue()
                release_mqtt.set()
                await client.async_close()

    asyncio.run(scenario())


def test_drive_timeout_before_dispatch_does_not_claim_delivery(monkeypatch):
    strings = cloud_strings("mova")
    methods = []

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        methods.append((await request.json())["data"]["method"])
        return web.json_response({"code": 80001})

    async def scenario():
        for attr in ("cloud_connected", "device_connected"):
            monkeypatch.setattr(DreameMowerDevice, attr, property(lambda _: True))
        async with server(monkeypatch, handler), ClientSession() as session:
            client = DreameLawnMowerClient(
                **{**OPTIONS, "account_type": "mova"},
                descriptor=DreameLawnMowerDescriptor(
                    did="42", name="Garden", model="mova.mower.g2529d",
                    display_model="LiDAX Ultra", account_type="mova", country="eu",
                ), session=session,
            )
            device = client._ensure_device()
            device._protocol.cloud._host = "host"
            device._ready = True
            device.available = True
            device._last_settings_request = time.time()
            device.data[DreameMowerProperty.STATE.value] = DreameMowerState.PAUSED
            try:
                with pytest.raises(
                    RemoteControlStateEvidenceError, match="No remote control",
                ):
                    await client.async_remote_control_move_step(velocity=100)
                assert client.last_drive_check["delivery"] == "not_sent"
                assert not client.last_drive_check["dispatched"]
                assert client.last_drive_check["cloud_code"] == 80001
                assert methods == ["get_properties"]
                assert not device._remote_control
            finally:
                await client.async_close()

    asyncio.run(scenario())


def configure(client, *, blocked=False, refresh_error=False):
    device = client._device
    client._async_update_device = AsyncMock(
        return_value=device,
        side_effect=DreameLawnMowerConnectionError("refresh failed")
        if refresh_error else None,
    )
    client._remote_control_support_from_device = lambda owner: SimpleNamespace(
        supported=True, state_block_reason="unsafe" if blocked else None,
    )
    return device


@pytest.mark.parametrize("account", ["dreame", "mova"])
@pytest.mark.parametrize("case", [
    "move", "stop", "unsafe", "unsafe_stop", "refresh_failed",
    "disconnect", "rejected", "missing", "replaced",
])
def test_remote_native_property(monkeypatch, account, case):
    strings = cloud_strings(account)
    requests = []

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        body = (await request.json())["data"]
        requests.append(body)
        assert body["method"] == "set_properties"
        row, = body["params"]
        assert {key: row[key] for key in ("did", "siid", "piid")} == {
            "did": "42", "siid": 4, "piid": 15}
        payload = json.loads(row["value"])
        stopping = case in {"stop", "unsafe_stop"}
        assert payload["spdv"] == (0 if stopping else 200)
        assert payload["spdw"] == 0
        assert payload["audio"] == "false"
        assert 0 <= payload["random"] < 65535
        if case == "disconnect":
            request.transport.close()
            return web.Response()
        return web.json_response({"code": 80001 if case == "rejected" else 0,
                                  "data": {} if case == "missing" else {
                                      "result": [{"code": 0}]}})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = client_for(session, account)
            state = configure(client, blocked=case in {"unsafe", "unsafe_stop"},
                              refresh_error=case in {"refresh_failed", "unsafe_stop"})
            if case == "replaced":
                client._async_update_device.return_value = object()
            stop = case in {"stop", "unsafe_stop"}
            try:
                operation = client.async_remote_control_move_step(
                    velocity=0 if stop else 200, prompt=False)
                if case in {"unsafe", "refresh_failed", "disconnect", "rejected",
                            "replaced"}:
                    with pytest.raises(DreameLawnMowerConnectionError):
                        await operation
                else:
                    assert await operation == (
                        None if case == "missing" else [{"code": 0}])
                assert len(requests) == (
                    0 if case in {"unsafe", "refresh_failed", "replaced"} else 1)
                assert client._async_update_device.await_count == (0 if stop else 1)
                assert state._remote_control == bool(requests)
                if case == "rejected":
                    report = client.last_drive_check
                    assert report["transport"] == "cloud"
                    assert report["cloud_code"] == 80001
                    assert report["dispatched"] and report["delivery"] == "unconfirmed"
                    assert "after dispatch" in report["reason"]
                assert not client._cloud_read_tasks
            finally:
                await client.async_close()
    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["refresh", "command"])
@pytest.mark.parametrize("stop", ["cancel", "close"])
def test_remote_native_cancellation(monkeypatch, stage, stop):
    strings = cloud_strings("dreame")
    writes = []

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(request):
            if request.path == strings[17]:
                return web.json_response(login_response(strings))
            writes.append(await request.json())
            entered.set()
            await release.wait()
            return web.json_response({"code": 0, "data": {"result": [{"code": 0}]}})

        async with server(monkeypatch, handler), ClientSession() as session:
            client = client_for(session)
            configure(client)
            if stage == "refresh":
                async def refresh(**kwargs):
                    entered.set()
                    await release.wait()
                    return client._device
                client._async_update_device = refresh
            operation = asyncio.create_task(
                client.async_remote_control_move_step(velocity=200))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                if stop == "close":
                    await asyncio.wait_for(client.async_close(), 2)
                else:
                    operation.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await operation
                assert len(writes) == (stage == "command")
                assert not client._cloud_read_tasks
            finally:
                release.set()
                await asyncio.gather(operation, return_exceptions=True)
                await client.async_close()
    asyncio.run(scenario())

@pytest.mark.parametrize("stopping", [False, True])
def test_remote_preparation_preserves_state_then_rpc_lock_order(monkeypatch, stopping):
    """MQTT state callbacks may request properties while holding state ownership."""
    import threading

    strings = cloud_strings("dreame")

    async def handler(request):
        if request.path == strings[17]:
            return web.json_response(login_response(strings))
        return web.json_response({"code": 0, "data": {"result": [{"code": 0}]}})

    async def scenario():
        async with server(monkeypatch, handler), ClientSession() as session:
            client = client_for(session)
            configure(client)
            state_lock = client._device._state_lock
            rpc_lock = client._device._protocol.cloud._operation_lock()
            state_held, support_entered = threading.Event(), threading.Event()
            acquired = []

            def callback():
                with state_lock:
                    state_held.set()
                    if support_entered.wait(2):
                        got_rpc = rpc_lock.acquire(timeout=0.5)
                        acquired.append(got_rpc)
                        if got_rpc:
                            rpc_lock.release()

            def support(device):
                support_entered.set()
                with state_lock:
                    return SimpleNamespace(supported=True, state_block_reason=None)

            client._remote_control_support_from_device = support
            thread = threading.Thread(target=callback)
            thread.start()
            try:
                assert await asyncio.to_thread(state_held.wait, 2)
                operation = asyncio.create_task(client.async_remote_control_move_step(
                    velocity=0 if stopping else 200))
                await asyncio.sleep(0.05)
                support_entered.set()
                await asyncio.wait_for(operation, 3)
                assert acquired == [True]
            finally:
                support_entered.set()
                await asyncio.to_thread(thread.join, 3)
                await client.async_close()
    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["cancel", "close"])
def test_remote_cancel_drains_preparation_without_dispatch(monkeypatch, stop):
    import threading

    async def scenario():
        async with ClientSession() as session:
            client = client_for(session)
            state = configure(client)
            entered, release = threading.Event(), threading.Event()

            def support(device):
                entered.set()
                assert release.wait(2)
                return SimpleNamespace(supported=True, state_block_reason=None)

            client._remote_control_support_from_device = support
            operation = asyncio.create_task(client.async_remote_control_stop())
            closing = None
            try:
                assert await asyncio.to_thread(entered.wait, 1)
                if stop == "close":
                    closing = asyncio.create_task(client.async_close())
                else:
                    operation.cancel()
                await asyncio.sleep(0.02)
                assert not operation.done()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(operation, 1)
                if closing:
                    await closing
                assert state._remote_control is False
                assert not client._cloud_read_tasks
            finally:
                release.set()
                await asyncio.gather(operation, return_exceptions=True)
                await client.async_close()
    asyncio.run(scenario())

@pytest.mark.parametrize(
    "kind", ["remote", "refresh", "authoritative", "cached", "identity"],
)
@pytest.mark.parametrize("stop", ["cancel", "close"])
def test_state_lock_wait_is_cancellable_before_holder_releases(monkeypatch, kind, stop):
    import threading
    from unittest.mock import Mock

    async def scenario():
        async with ClientSession() as session:
            client = client_for(session)
            state = configure(client)
            held, release = threading.Event(), threading.Event()
            state_lock = client._device._state_lock

            def hold_state():
                with state_lock:
                    held.set()
                    release.wait(30)

            thread = threading.Thread(target=hold_state)
            thread.start()
            snapshot = Mock()
            client._snapshot_from_device = snapshot
            operation = None
            try:
                assert await asyncio.to_thread(held.wait, 10)
                methods = {
                    "remote": client.async_remote_control_stop,
                    "refresh": client.async_refresh,
                    "authoritative": client.async_refresh_authoritative_snapshot,
                    "cached": client._async_cached_authoritative_snapshot,
                    "identity": client._async_get_cached_start_mowing_session_identity,
                }
                operation = asyncio.create_task(methods[kind]())
                await asyncio.sleep(0.05)
                assert not operation.done()
                if stop == "close":
                    await asyncio.wait_for(client.async_close(), 10)
                else:
                    operation.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(operation, 10)
                assert not release.is_set()
                assert state._remote_control is False
                snapshot.assert_not_called()
                assert not client._cloud_read_tasks
            finally:
                release.set()
                await asyncio.to_thread(thread.join, 10)
                if operation:
                    await asyncio.gather(operation, return_exceptions=True)
                await client.async_close()
    asyncio.run(scenario())


@pytest.mark.parametrize("control", ["stop", "zero", "pause", "cancel"])
def test_controls_preempt_slow_drive_preview(monkeypatch, control):
    async def scenario():
        async with ClientSession() as session:
            client = client_for(session)
            reading = asyncio.Event()
            released = asyncio.Event()

            async def step(owner, rotation, velocity, prompt, *, check_only=False):
                if check_only:
                    reading.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        released.set()
                assert released.is_set()
                assert (rotation, velocity) == (0, 0)
                return "stopped"

            monkeypatch.setattr(
                client_remote_control, "async_remote_control_step", step,
            )
            preview = asyncio.create_task(client.async_remote_control_preflight())
            await asyncio.wait_for(reading.wait(), 2)
            async def interrupt():
                assert released.is_set()
                return True

            monkeypatch.setattr(client, "_async_pause_mowing", interrupt)
            monkeypatch.setattr(client, "_async_cancel_current_task", interrupt)
            command = {
                "stop": client.async_remote_control_stop,
                "zero": client.async_remote_control_move_step,
                "pause": client.async_pause,
                "cancel": client.async_cancel_current_task,
            }[control]
            result = await asyncio.wait_for(command(), 2)
            assert result == {"stop": "stopped", "zero": "stopped",
                              "pause": None, "cancel": True}[control]
            with pytest.raises(DreameLawnMowerConnectionError, match="interrupted"):
                await preview
            assert not client._task_control_gate.locked()
            assert not client._cloud_read_tasks

    asyncio.run(scenario())
