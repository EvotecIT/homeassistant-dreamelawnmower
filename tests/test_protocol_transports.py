"""Standalone client queue and legacy LAN contracts without Home Assistant."""

from __future__ import annotations

import logging
from importlib.util import find_spec
from queue import Queue
from threading import Thread
from typing import Any
from unittest.mock import Mock

import pytest

from dreame_lawn_mower_client._loader import load_internal_module

protocol = load_internal_module("protocol")
protocol_cloud = load_internal_module("protocol_cloud")
DeviceException = load_internal_module("exceptions").DeviceException

requires_miio = pytest.mark.skipif(
    find_spec("miio") is None, reason="install the miio extra for legacy LAN tests",
)


@pytest.mark.parametrize(
    "transport",
    ["cloud", pytest.param("lan", marks=[pytest.mark.miio, requires_miio])],
)
@pytest.mark.parametrize("failure", ["operation", "callback"])
def test_request_failure_delivers_once_and_does_not_strand_queue(
    transport: str,
    failure: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Real queues finish failed items, preserve order and consume the stop marker."""
    cls = (
        protocol_cloud.DreameMowerDreameHomeCloudProtocol
        if transport == "cloud"
        else protocol.DreameMowerDeviceProtocol
    )
    owner = object.__new__(cls)
    owner._queue = Queue()
    marker = "private-device-value"
    delivered: list[tuple[str, Any]] = []
    invoked: list[tuple[str, Any, int]] = []
    escaped: list[Exception] = []

    def dispatch(method: str, params: Any, retries: int) -> Any:
        invoked.append((method, params, retries))
        if method == "first" and failure == "operation":
            raise DeviceException(marker)
        return method + "-result"

    def first_callback(value: Any) -> None:
        delivered.append(("first", value))
        if failure == "callback":
            raise DeviceException(marker)

    if transport == "cloud":
        owner._api_call = dispatch
    else:
        owner.send = dispatch
    owner._queue.put((first_callback, "first", {"siid": 1}, 0))
    owner._queue.put(
        (lambda value: delivered.append(("second", value)), "second", [], 2)
    )
    owner._queue.put(())

    def run() -> None:
        try:
            owner._api_task()
        except Exception as err:
            escaped.append(err)

    with caplog.at_level(logging.DEBUG):
        worker = Thread(target=run, daemon=True)
        worker.start()
        worker.join(2)
    assert not worker.is_alive()
    assert escaped == []
    assert invoked == [("first", {"siid": 1}, 0), ("second", [], 2)]
    assert delivered == [
        ("first", None if failure == "operation" else "first-result"),
        ("second", "second-result"),
    ]
    assert owner._queue.unfinished_tasks == 0
    assert "DeviceException" in caplog.text
    assert marker not in caplog.text


@pytest.mark.miio
@requires_miio
def test_legacy_credentials_use_original_protocol_import() -> None:
    from miio.miioprotocol import MiIOProtocol

    DreameMowerDeviceProtocol = protocol.DreameMowerDeviceProtocol

    facade = protocol.DreameMowerProtocol()
    facade.set_credentials("192.0.2.1", "01" * 16)
    assert type(facade.device) is DreameMowerDeviceProtocol
    assert isinstance(facade.device, MiIOProtocol)
    assert facade.device.ip == "192.0.2.1"


@pytest.mark.miio
@requires_miio
def test_reapplying_lan_credentials_preserves_discovery_and_changes_reset_it() -> None:
    """An unchanged token does not invalidate a valid MiIO discovery."""
    token = "01" * 16
    owner = protocol.DreameMowerDeviceProtocol("192.0.2.1", token)
    owner._discovered = True
    owner.set_credentials("192.0.2.1", token)
    assert owner.connected
    owner.set_credentials("192.0.2.2", "02" * 16)
    assert not owner.connected
    assert owner.ip == "192.0.2.2"
    assert owner.token == bytes.fromhex("02" * 16)


@pytest.mark.miio
@requires_miio
def test_invalid_lan_credentials_do_not_partially_replace_current_identity() -> None:
    """Reject malformed hex before changing the active endpoint or discovery."""
    token = "01" * 16
    owner = protocol.DreameMowerDeviceProtocol("192.0.2.1", token)
    owner._discovered = True
    with pytest.raises(ValueError):
        owner.set_credentials("192.0.2.2", "not-hex")
    assert owner.ip == "192.0.2.1"
    assert owner.token == bytes.fromhex(token)
    assert owner.connected


@pytest.mark.miio
@requires_miio
@pytest.mark.parametrize("started", [False, True])
def test_lan_disconnect_rejects_work_and_completes_callback(started, caplog):
    owner = protocol.DreameMowerDeviceProtocol("192.0.2.1", "01" * 16)
    owner.send = Mock(return_value="delivered")
    results = []
    if started:
        owner.send_async(results.append, "before")
    worker = owner._thread
    owner.disconnect()
    owner.disconnect()
    if worker:
        worker.join(timeout=3)
        assert not worker.is_alive()
        assert results == ["delivered"]
    owner.send_async(results.append, "after")
    assert owner._thread is worker
    assert results == (["delivered", None] if started else [None])
    assert owner.send.call_count == int(started)
    assert owner._queue.unfinished_tasks == 0

    def rejected(response):
        owner.disconnect()
        results.append(response)
        raise ValueError("private-device-value")

    sender = Thread(target=owner.send_async, args=(rejected, "closed"), daemon=True)
    sender.start()
    sender.join(timeout=3)
    assert not sender.is_alive()
    assert results[-2:] == [None, None]
    assert "ValueError" in caplog.text
    assert "private-device-value" not in caplog.text
    with pytest.raises(DeviceException, match="disconnected"):
        owner.send_async(None, "after")
    assert not owner.connected
