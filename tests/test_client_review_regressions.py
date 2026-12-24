"""Regression checks for Codex review findings in the client helpers."""

from __future__ import annotations

import asyncio
import ssl
import threading
from dataclasses import replace
from hashlib import sha256
from importlib import import_module
from importlib.resources import files
from inspect import signature
from types import SimpleNamespace

import pytest

from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
    client_mqtt_connection,
    mqtt_tls,
    protocol_cloud,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.client import (
    _normalize_cloud_firmware_check,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.runtime_state import (
    snapshot_session_control_state,
    snapshot_with_cloud_presence,
)
from dreame_lawn_mower_client import DreameLawnMowerClient
from dreame_lawn_mower_client.client import DreameLawnMowerConnectionError
from dreame_lawn_mower_client.models import (
    DreameLawnMowerDescriptor,
    DreameLawnMowerSnapshot,
)


def _client() -> DreameLawnMowerClient:
    return DreameLawnMowerClient(
        username="user@example.invalid",
        password="secret",
        country="eu",
        account_type="dreame",
        descriptor=DreameLawnMowerDescriptor(
            did="device-1",
            name="Garden Mower",
            model="dreame.mower.g2408",
            display_model="A2",
            account_type="dreame",
            country="eu",
        ),
    )


def test_async_close_bounds_device_disconnect_on_daemon_thread(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        client = _client()
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        daemon_values: list[bool] = []

        class _BlockingDevice:
            def listen(self, callback) -> None:
                assert callback is None

            def disconnect(self) -> None:
                daemon_values.append(threading.current_thread().daemon)
                started.set()
                release.wait()
                finished.set()

        client._device = _BlockingDevice()  # type: ignore[assignment]
        client_module = import_module(DreameLawnMowerClient.__module__)
        monkeypatch.setattr(
            client_module,
            "_DEVICE_DISCONNECT_TIMEOUT_SECONDS",
            0.01,
        )

        await asyncio.wait_for(client.async_close(), timeout=1)

        assert started.is_set()
        assert daemon_values == [True]
        assert not finished.is_set()
        assert client._device is None

        release.set()
        for _ in range(100):
            if finished.is_set():
                break
            await asyncio.sleep(0.001)
        assert finished.is_set()

    asyncio.run(scenario())


def test_async_close_blocks_replacement_device_creation(monkeypatch) -> None:
    async def scenario() -> None:
        client = _client()
        started = threading.Event()
        release = threading.Event()

        class _BlockingDevice:
            def listen(self, callback) -> None:
                assert callback is None

            def disconnect(self) -> None:
                started.set()
                release.wait()

        client._device = _BlockingDevice()  # type: ignore[assignment]
        client_module = import_module(DreameLawnMowerClient.__module__)
        monkeypatch.setattr(
            client_module,
            "_DEVICE_DISCONNECT_TIMEOUT_SECONDS",
            1.0,
        )

        closing = asyncio.create_task(client.async_close())
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.001)
        assert started.is_set()

        with pytest.raises(
            DreameLawnMowerConnectionError,
            match="shutting down",
        ):
            client._ensure_device()

        release.set()
        await asyncio.wait_for(closing, timeout=1)
        assert client._device is None

    asyncio.run(scenario())


def test_async_close_restores_device_when_listener_detach_fails() -> None:
    async def scenario() -> None:
        client = _client()

        class _FailingDevice:
            def listen(self, callback) -> None:
                del callback
                raise RuntimeError("listener detach failed")

        device = _FailingDevice()
        client._device = device  # type: ignore[assignment]

        with pytest.raises(RuntimeError, match="listener detach failed"):
            await client.async_close()

        assert client._device is device
        with pytest.raises(
            DreameLawnMowerConnectionError,
            match="shutting down",
        ):
            client._ensure_device()

    asyncio.run(scenario())


def test_device_creation_without_external_listener_preserves_internal_callbacks(
    monkeypatch,
) -> None:
    class FakeDevice:
        def __init__(self, *args):
            del args
            self._property_update_callback = {1: [object()]}
            self.listen_calls = []

        def listen(self, callback) -> None:
            self.listen_calls.append(callback)
            if callback is None:
                self._property_update_callback = {}

    internal_device = import_module("_dreame_lawn_mower_client_internal.device")
    monkeypatch.setattr(internal_device, "DreameMowerDevice", FakeDevice)
    client = _client()

    created = client._ensure_device()

    assert created.listen_calls == []
    assert created._property_update_callback


def _firmware_device() -> SimpleNamespace:
    return SimpleNamespace(
        info=SimpleNamespace(
            firmware_version="1.0.0",
            raw={},
        ),
        status=SimpleNamespace(),
        data={},
    )


def _snapshot(*, available: bool = True) -> DreameLawnMowerSnapshot:
    return DreameLawnMowerSnapshot(
        descriptor=_client().descriptor,
        available=available,
        state="charging_completed",
        state_name="Charging complete",
        activity="docked",
    )


def test_cloud_offline_presence_marks_cached_snapshot_unavailable() -> None:
    snapshot = snapshot_with_cloud_presence(_snapshot(), {"online": False})

    assert snapshot.online is False
    assert snapshot.available is False


def test_cloud_online_presence_keeps_successful_snapshot_available() -> None:
    snapshot = snapshot_with_cloud_presence(_snapshot(), {"online": True})

    assert snapshot.online is True
    assert snapshot.available is True


def test_session_control_state_uses_active_heartbeat_at_dock() -> None:
    snapshot = replace(
        _snapshot(),
        task_status="paused",
        mowing_session_active=True,
    )

    assert snapshot_session_control_state(snapshot) == "paused"


def test_session_control_state_respects_explicit_inactive_heartbeat() -> None:
    snapshot = replace(
        _snapshot(),
        state="paused",
        mowing_session_active=False,
    )

    assert snapshot_session_control_state(snapshot) == "idle"


def test_session_control_state_falls_back_without_heartbeat_evidence() -> None:
    snapshot = replace(
        _snapshot(),
        state="returning",
        mowing_session_active=None,
    )

    assert snapshot_session_control_state(snapshot) == "returning"


def test_cloud_presence_throttles_empty_refresh_without_reusing_cached_success(
    monkeypatch,
) -> None:
    client = _client()
    calls = 0

    async def empty_refresh(*, language: str | None = None):
        nonlocal calls
        calls += 1
        return None

    client._latest_cloud_device_info = {"online": True}
    client._cloud_device_info_refreshed_at = 0.0
    client.async_get_cloud_device_info = empty_refresh
    monkeypatch.setattr(
        "custom_components.dreame_lawn_mower.dreame_lawn_mower_client.client."
        "time.monotonic",
        lambda: 100.0,
    )

    for _ in range(2):
        with pytest.raises(DreameLawnMowerConnectionError, match="unavailable"):
            asyncio.run(client._async_get_cached_cloud_device_info())
    assert calls == 1
    assert client._cloud_device_info_refreshed_at == 100.0


def test_cloud_presence_throttles_failures_and_recovers_after_interval(monkeypatch):
    client = _client()
    calls = 0

    async def failed_refresh(*, language: str | None = None):
        nonlocal calls
        calls += 1
        raise DreameLawnMowerConnectionError("presence unavailable")

    client.async_get_cloud_device_info = failed_refresh
    monkeypatch.setattr(
        "custom_components.dreame_lawn_mower.dreame_lawn_mower_client.client."
        "time.monotonic",
        lambda: 100.0,
    )

    try:
        asyncio.run(client._async_get_cached_cloud_device_info())
    except DreameLawnMowerConnectionError:
        pass
    else:
        raise AssertionError("Expected the first presence refresh to fail")

    with pytest.raises(DreameLawnMowerConnectionError, match="presence unavailable"):
        asyncio.run(client._async_get_cached_cloud_device_info())
    assert calls == 1
    assert client._cloud_device_info_refreshed_at == 100.0

    async def recovered_refresh(*, language: str | None = None):
        return {"online": True}

    client.async_get_cloud_device_info = recovered_refresh
    monkeypatch.setattr(
        "custom_components.dreame_lawn_mower.dreame_lawn_mower_client.client."
        "time.monotonic", lambda: 161.0,
    )
    assert asyncio.run(client._async_get_cached_cloud_device_info()) == {"online": True}
    assert client._cloud_device_info_error is None


def test_cloud_presence_reuses_native_result_until_refresh_interval(monkeypatch):
    client = _client()
    clock = [100.0]
    calls = []
    core = import_module(client._async_get_cached_cloud_device_info.__module__)
    monkeypatch.setattr(core, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    async def read_info(*, language):
        calls.append(language)
        return {"online": len(calls) == 1}

    client.async_get_cloud_device_info = read_info

    async def scenario():
        assert await client._async_get_cached_cloud_device_info() == {"online": True}
        clock[0] += 1
        assert await client._async_get_cached_cloud_device_info() == {"online": True}
        assert calls == ["en"]
        clock[0] += core._CLOUD_PRESENCE_REFRESH_INTERVAL
        assert await client._async_get_cached_cloud_device_info() == {"online": False}
        assert calls == ["en", "en"]

    asyncio.run(scenario())


def test_cloud_mqtt_client_trusts_vendor_ca_with_verified_tls(monkeypatch) -> None:
    mqtt_clients = []
    constructor = signature(protocol_cloud.mqtt_client.Client)

    class _MqttClient:
        def __init__(self, *args, **kwargs) -> None:
            constructor.bind(*args, **kwargs)
            self.tls_context = None
            self.tls_insecure = None
            self.connected_to = None
            mqtt_clients.append(self)

        def reconnect_delay_set(self, *args) -> None:
            pass

        def tls_set_context(self, context) -> None:
            self.tls_context = context

        def tls_insecure_set(self, value) -> None:
            self.tls_insecure = value

        def username_pw_set(self, *args) -> None:
            pass

        def connect(self, host, port, keepalive) -> None:
            self.connected_to = (host, port, keepalive)

        def loop_start(self) -> None:
            pass

    monkeypatch.setattr(protocol_cloud.mqtt_client, "Client", _MqttClient)

    cloud = protocol_cloud.DreameMowerDreameHomeCloudProtocol(
        "user@example.invalid",
        "secret",
        "eu",
        "device-1",
    )
    cloud._logged_in = True
    cloud._uid = "uid-1"
    cloud._did = "device-1"
    cloud._model = "dreame.mower.g2408"
    cloud._host = "mqtt.example.invalid:8883"
    cloud._key = "client-key"
    cloud._uuid = "uuid-1"
    cloud._strings = [""] * 57
    cloud._strings[7] = "topic"
    cloud._strings[53] = "agent-"
    cloud._strings[54] = "-"
    monkeypatch.setattr(cloud, "get_device_info", lambda: {"did": "device-1"})

    result = cloud.connect(message_callback=lambda data: None)

    assert result == {"did": "device-1"}
    assert len(mqtt_clients) == 1
    context = mqtt_clients[0].tls_context
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert not context.verify_flags & ssl.VERIFY_X509_STRICT

    vendor_root_pem = (
        files(mqtt_tls.__package__)
        .joinpath("certs", "dreame_mqtt_root_ca.pem")
        .read_text(encoding="ascii")
    )
    vendor_root_der = ssl.PEM_cert_to_DER_cert(vendor_root_pem)
    assert sha256(vendor_root_der).hexdigest() == (
        "6db9ea84c7e4c9aec692cd540ff52381f5e37dae47df8ebeb948a4461aeae425"
    )
    assert vendor_root_der in context.get_ca_certs(binary_form=True)
    assert mqtt_clients[0].tls_insecure is False
    assert mqtt_clients[0].connected_to == ("mqtt.example.invalid", 8883, 50)


def test_get_voice_settings_does_not_synthesize_prompt_flags() -> None:
    client = _client()
    client._sync_call_app_action = lambda payload, **kwargs: {  # type: ignore[method-assign]
        "m": "r",
        "r": 0,
        "d": {"LANG": [8, 13], "VOL": 100},
    }

    result = client._sync_get_voice_settings()

    assert result["available"] is True
    assert result["present_config_keys"] == ["LANG", "VOL"]
    assert result["voice_language_index"] == 13
    assert result["volume"] == 100
    assert "voice_prompts" not in result
    assert "general_prompt_voice" not in result


def test_get_voice_settings_requires_supported_keys() -> None:
    client = _client()
    client._sync_call_app_action = lambda payload, **kwargs: {  # type: ignore[method-assign]
        "m": "r",
        "r": 0,
        "d": {"OTHER": 1},
    }

    result = client._sync_get_voice_settings()

    assert result["available"] is False
    assert result["present_config_keys"] == []
    assert "voice_prompts" not in result


@pytest.mark.parametrize(
    ("method_name", "argument"),
    [
        ("_sync_set_voice_language", 13),
        ("_sync_set_voice_volume", 50),
        ("_sync_set_voice_prompts", [1, 0, 1, 0]),
    ],
)
def test_voice_writes_require_explicit_mower_acknowledgement(
    method_name: str,
    argument: object,
) -> None:
    client = _client()
    client._sync_call_app_action = lambda payload: None  # type: ignore[method-assign]  # noqa: ARG005

    with pytest.raises(DreameLawnMowerConnectionError, match="did not acknowledge"):
        getattr(client, method_name)(argument)


def test_get_firmware_update_support_skips_debug_catalog_by_default(
    monkeypatch,
) -> None:
    client = _client()

    monkeypatch.setattr(client, "_ensure_device", lambda: _firmware_device())
    monkeypatch.setattr(client, "_sync_get_cloud_device_info", lambda language: None)
    monkeypatch.setattr(
        client,
        "_sync_get_cloud_device_list_page",
        lambda current, size, language, master, shared_status: None,
    )
    monkeypatch.setattr(
        client,
        "_sync_get_cloud_firmware_check",
        lambda language: {
            "available": True,
            "update_available": False,
        },
    )
    monkeypatch.setattr(
        client,
        "_sync_get_batch_ota_info",
        lambda: {
            "available": True,
            "update_available": False,
        },
    )
    monkeypatch.setattr(
        client,
        "_sync_get_debug_ota_catalog",
        lambda **kwargs: (_ for _ in ()).throw(
            AssertionError("debug OTA catalog should be opt-in")
        ),
    )

    result = client._sync_get_firmware_update_support()

    assert result.debug_catalog_available is None
    assert "debug_ota_catalog" not in result.evidence


def test_get_firmware_update_support_reports_retired_catalog_when_requested(
    monkeypatch,
) -> None:
    client = _client()

    monkeypatch.setattr(client, "_ensure_device", lambda: _firmware_device())
    monkeypatch.setattr(client, "_sync_get_cloud_device_info", lambda language: None)
    monkeypatch.setattr(
        client,
        "_sync_get_cloud_device_list_page",
        lambda current, size, language, master, shared_status: None,
    )
    monkeypatch.setattr(
        client,
        "_sync_get_cloud_firmware_check",
        lambda language: {
            "available": True,
            "update_available": False,
        },
    )
    monkeypatch.setattr(
        client,
        "_sync_get_batch_ota_info",
        lambda: {
            "available": True,
            "update_available": False,
        },
    )
    result = client._sync_get_firmware_update_support(include_debug_ota_catalog=True)

    assert result.debug_catalog_available is False
    assert not result.debug_catalog_latest_release_candidates
    assert result.evidence["debug_ota_catalog"] == {
        "source": "debug_ota_catalog",
        "available": False,
        "status": "disabled",
        "reason": "source_no_longer_trusted",
        "errors": {"type": "array", "count": 1},
    }


def test_get_firmware_update_support_still_checks_firmware_after_metadata_error(
    monkeypatch,
) -> None:
    client = _client()

    monkeypatch.setattr(client, "_ensure_device", lambda: _firmware_device())
    monkeypatch.setattr(
        client,
        "_sync_get_cloud_device_info",
        lambda language: (_ for _ in ()).throw(
            DreameLawnMowerConnectionError("device info unavailable")
        ),
    )
    monkeypatch.setattr(
        client,
        "_sync_get_cloud_device_list_page",
        lambda current, size, language, master, shared_status: None,
    )
    monkeypatch.setattr(
        client,
        "_sync_get_cloud_firmware_check",
        lambda language: {
            "available": True,
            "update_available": True,
            "latest_version": "1.1.0",
        },
    )
    monkeypatch.setattr(
        client,
        "_sync_get_batch_ota_info",
        lambda: {
            "available": True,
            "update_available": False,
        },
    )

    result = client._sync_get_firmware_update_support()

    assert result.cloud_check_available is True
    assert result.cloud_check_update_available is True
    assert result.latest_version == "1.1.0"
    assert result.cloud_error is not None
    assert "cloud_device_info: device info unavailable" in result.cloud_error


def test_cloud_firmware_check_marks_error_response_unavailable(monkeypatch) -> None:
    client = _client()

    class _Cloud:
        def check_device_version(self, language=None):
            return {
                "code": 500,
                "success": False,
                "msg": "backend unavailable",
            }

    monkeypatch.setattr(client, "_sync_get_cloud_protocol", lambda: _Cloud())
    monkeypatch.setattr(client, "_ensure_device", lambda: _firmware_device())

    result = client._sync_get_cloud_firmware_check()

    assert result["available"] is False
    assert result["update_available"] is None
    assert result["errors"] == [
        {
            "stage": "response",
            "error": "cloud_error",
            "code": 500,
            "success": False,
            "msg": "backend unavailable",
        }
    ]


def test_cloud_firmware_check_flattens_structured_release_notes() -> None:
    result = _normalize_cloud_firmware_check(
        {
            "curVersion": "4.3.6_0447",
            "newVersion": "4.3.6_0550",
            "hasNewFirmware": True,
            "description": (
                '{"en":["1. Optimize WiFi connection experience.",'
                '{"content":"2. Optimize recharge logic.<br>3. Improve stability."},'
                '{"detail":"4. Fix known issues."}]}'
            ),
        }
    )

    assert result["changelog_available"] is True
    assert result["changelog"] == (
        "1. Optimize WiFi connection experience.\n"
        "2. Optimize recharge logic.\n"
        "3. Improve stability.\n"
        "4. Fix known issues."
    )


def test_cloud_firmware_check_keeps_error_description_unavailable() -> None:
    result = _normalize_cloud_firmware_check(
        {
            "curVersion": "4.3.6_0320",
            "newVersion": "4.3.6_0447",
            "hasNewFirmware": True,
            "description": '{"code":10005,"success":false,"msg":"missing lang"}',
        }
    )

    assert result["changelog"] is None
    assert result["changelog_available"] is False
    assert result["changelog_error"] == {
        "code": 10005,
        "success": False,
        "msg": "missing lang",
    }


@pytest.mark.parametrize("failure", ["cancel", "error"])
def test_mqtt_close_failure_still_drains_device_cleanup(failure) -> None:
    async def scenario() -> None:
        client = _client()
        draining = asyncio.Event()
        release = asyncio.Event()
        disconnected = threading.Event()

        async def connection() -> None:
            try:
                await asyncio.Future()
            finally:
                draining.set()
                await release.wait()
                if failure == "error":
                    raise RuntimeError("connection cleanup failed")

        class Device:
            def listen(self, callback) -> None:
                assert callback is None

            def disconnect(self) -> None:
                disconnected.set()

        client._device = Device()
        owner = client_mqtt_connection.NativeMqttConnection(client)
        client._native_mqtt_connection = owner
        owner._task = asyncio.create_task(connection())
        await asyncio.sleep(0)
        closing = asyncio.create_task(client.async_close())
        await asyncio.wait_for(draining.wait(), 1)
        if failure == "cancel":
            closing.cancel()
            await asyncio.sleep(0)
            closing.cancel()
            await asyncio.sleep(0)
        assert not disconnected.is_set()
        release.set()
        expected = asyncio.CancelledError if failure == "cancel" else RuntimeError
        with pytest.raises(expected):
            await asyncio.wait_for(closing, 1)
        assert disconnected.is_set()

    asyncio.run(scenario())
