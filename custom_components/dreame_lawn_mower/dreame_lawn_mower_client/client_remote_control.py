"""Native remote-control writes sharing existing safety and payload policy."""
from __future__ import annotations

import copy
import time
from datetime import UTC, datetime
from threading import Event
from typing import TYPE_CHECKING, Any

from .client_refresh import _run_state_worker, async_update_device
from .client_rpc import async_device_rpc
from .client_state_reads import read_locked_device_state
from .device_property_read import DRIVE_SAFETY_PROPERTIES, LidaxRemoteControlRead
from .device_types import DreameMowerProperty
from .exceptions import (
    DeviceException,
    DreameLawnMowerCloudAPIError,
    DreameLawnMowerConnectionError,
    InvalidActionException,
    RemoteControlStateEvidenceError,
)
from .models import LIDAX_ULTRA_1200_MODEL

if TYPE_CHECKING:
    from .client import DreameLawnMowerClient
    from .cloud_session import DreameCloudSession
    from .device import DreameMowerDevice


def _live_drive_state(device: DreameMowerDevice) -> tuple[object, ...]:
    """Capture live inputs separately from the isolated cloud projection."""
    return (
        device._mqtt_generation,
        device._task_state_changed_at,
        device._error_observed_at,
        *(
            copy.deepcopy(device.data.get(prop.value))
            for prop in DRIVE_SAFETY_PROPERTIES
        ),
    )


async def async_remote_control_step(
    client: DreameLawnMowerClient, rotation: int, velocity: int,
    prompt: bool | None, *, check_only: bool = False,
) -> Any:
    """Require fresh state for movement; allow stops without a fresh read."""
    deadline = time.monotonic() + 20
    checking = bool(rotation or velocity or check_only)
    report: dict[str, Any] = {
        "checked_at": datetime.now(UTC).isoformat(),
        "check_only": check_only,
        "preflight": "unavailable",
        "fault_evidence": "unknown",
        "dispatched": False,
        "delivery": "not_sent",
        "transport": "cloud",
    }

    async def send(_cloud: DreameCloudSession) -> Any:
        refreshed_device = None
        remote_read = None
        live = client._device
        baseline = None
        if check_only and live is not None:
            if not live._state_lock.acquire(blocking=False):
                raise RemoteControlStateEvidenceError("Mower state is updating.")
            try:
                baseline = _live_drive_state(live)
            finally:
                live._state_lock.release()
        if checking:
            if client._descriptor.model == LIDAX_ULTRA_1200_MODEL:
                remote_read = LidaxRemoteControlRead()
            if check_only:
                refreshed_device = await async_update_device(
                    client, force_request_properties=True, deadline=deadline,
                    remote_read=remote_read, drive_preview=True,
                )
            elif remote_read is not None:
                refreshed_device = await client._async_update_device(
                    force_request_properties=True, deadline=deadline,
                    remote_read=remote_read,
                )
            else:
                refreshed_device = await client._async_update_device(
                    force_request_properties=True, deadline=deadline,
                )
            if remote_read is not None:
                report["fault_evidence"] = "clear"

        def require_fresh_evidence(device: DreameMowerDevice) -> None:
            if remote_read is not None and not remote_read.still_safe(device):
                raise RemoteControlStateEvidenceError(
                    "Mower safety evidence changed during manual-drive preparation."
                )

        prepared: tuple[int, int, str] | None = None
        prepared_device: DreameMowerDevice | None = None

        async def prepare_device(device: DreameMowerDevice) -> None:
            nonlocal prepared, prepared_device
            cancelled = Event()

            def require_current() -> None:
                if (cancelled.is_set() or client._closing
                        or client._device is not (live if check_only else device)
                        or time.monotonic() >= deadline):
                    raise DreameLawnMowerConnectionError(
                        "Remote-control preparation expired or was cancelled"
                    )
                if refreshed_device is not None and device is not refreshed_device:
                    raise DreameLawnMowerConnectionError(
                        "Device changed after remote-control safety refresh"
                    )

            def prepare(device: DreameMowerDevice) -> tuple[int, int, str] | None:
                require_current()
                reader = copy.copy(client) if check_only else client
                support = reader._remote_control_support_from_device(device)
                require_current()
                if not support.supported:
                    raise DreameLawnMowerConnectionError(
                        support.reason or "Remote control is not supported."
                    )
                if checking and support.state_block_reason:
                    report["reason"] = support.state_block_reason
                    report["preflight"] = "blocked"
                    raise DreameLawnMowerConnectionError(support.state_block_reason)
                require_fresh_evidence(device)
                if remote_read is not None:
                    remote_read.prepare(device)
                if check_only:
                    return None
                siid, piid, payload = device._prepare_remote_control_step(
                    rotation, velocity, prompt,
                )
                return siid, piid, payload

            try:
                prepared = await _run_state_worker(
                    lambda: read_locked_device_state(device, prepare, require_current),
                    cancelled,
                )
                prepared_device = device
            finally:
                cancelled.set()

        def verify_dispatch(device: DreameMowerDevice) -> None:
            expected = live if check_only else device
            if client._closing or client._device is not expected:
                raise DreameLawnMowerConnectionError(
                    "Device changed before remote-control dispatch"
                )
            require_fresh_evidence(device)
            pending = device._native_drive_telemetry_pending
            if remote_read is not None and pending is not None and pending():
                raise RemoteControlStateEvidenceError(
                    "New mower telemetry is pending before manual drive."
                )
            report["preflight"] = "passed"

        if check_only:
            if refreshed_device is None:
                raise DreameLawnMowerConnectionError("No current mower state.")
            await prepare_device(refreshed_device)
            # A property poll can change live.data without any MQTT message.
            # Keep the final comparison and verdict atomic with state workers.
            if live is None or not live._state_lock.acquire(blocking=False):
                raise RemoteControlStateEvidenceError("Mower state is updating.")
            try:
                if baseline != _live_drive_state(live) or (
                    remote_read is not None
                    and (remote_read._newer_task_telemetry(live)
                         or remote_read._heartbeat_fault_since_read(live)
                         or remote_read._conflicts(
                             live, refreshed_device.data.get(
                                 DreameMowerProperty.STATE.value, -1,
                             )
                         ))
                ):
                    raise RemoteControlStateEvidenceError(
                        "Mower telemetry changed during the safety check."
                    )
                verify_dispatch(refreshed_device)
            finally:
                live._state_lock.release()
            return report

        async def command(device: DreameMowerDevice, cloud: DreameCloudSession,
                          protocol: Any, request_id: int) -> Any:
            if prepared is None or device is not prepared_device:
                raise DreameLawnMowerConnectionError(
                    "Device changed after remote-control preparation"
                )
            def on_dispatch() -> None:
                # Do not acquire the state lock under RPC ownership.
                verify_dispatch(device)
                report.update(dispatched=True, delivery="unconfirmed")
                device._remote_control = True

            siid, piid, payload = prepared
            return await cloud.async_command_device_property(
                client._descriptor.did, protocol._host, request_id,
                siid, piid, payload, deadline=deadline,
                on_dispatch=on_dispatch if remote_read is None else None,
                on_send=on_dispatch if remote_read is not None else None,
            )

        try:
            return await async_device_rpc(
                client, command, deadline=deadline, prepare=prepare_device,
            )
        except (DeviceException, InvalidActionException) as error:
            raise DreameLawnMowerConnectionError(str(error)) from error

    try:
        result = await client._async_cloud_read(send)
        if report["dispatched"]:
            report["delivery"] = "cloud_replied"
        return result
    except RemoteControlStateEvidenceError as error:
        report.update(preflight="blocked", reason=str(error))
        if "fault status" in str(error):
            report.update(
                blocking_property="1.1" if "(1.1," in str(error) else "2.2",
                fault_evidence="not_clear",
            )
        if not check_only:
            raise
        return report
    except DreameLawnMowerConnectionError as error:
        cause = error.__cause__
        if isinstance(cause, DreameLawnMowerCloudAPIError):
            report["cloud_code"] = cause.code
            if cause.code == 80001:
                report["reason"] = (
                    "Cloud timeout after dispatch. Delivery is unconfirmed. "
                    "Check the mower in person before sending another command."
                    if report["dispatched"] else
                    "Cloud timeout (80001). No remote control command was sent."
                )
                if not report["dispatched"] and not check_only:
                    raise RemoteControlStateEvidenceError(report["reason"]) from error
        if not check_only:
            raise
        report.setdefault("reason", "Could not verify current mower state.")
        return report
    finally:
        if checking:
            client.last_drive_check = dict(report)
