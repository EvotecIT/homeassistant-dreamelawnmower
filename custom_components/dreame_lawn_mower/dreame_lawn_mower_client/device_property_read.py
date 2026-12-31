"""Fresh property evidence required before state-changing command decisions."""

import copy
import time
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypedDict

from .app_protocol import (
    MOWER_BATTERY_PROPERTY_KEY,
    MOWER_ERROR_PROPERTY_KEY,
    MOWER_RAW_STATUS_PROPERTY_KEY,
    MOWER_STATE_PROPERTY_KEY,
    decode_mower_status_blob,
    lidax_heartbeat_codes,
    mower_state_key,
)
from .device_code_semantics import mower_device_code_name
from .device_types import (
    DreameMowerChargingStatus,
    DreameMowerProperty,
    DreameMowerState,
    DreameMowerStateOld,
)
from .exceptions import (
    DeviceUpdateFailedException,
    RemoteControlStateEvidenceError,
    VideoStateEvidenceError,
)
from .models import (
    LIDAX_ULTRA_1200_MODEL,
    MIN_REMOTE_CONTROL_BATTERY_LEVEL,
    DreameLawnMowerStatusBlob,
)
from .runtime_state import DOCKED_TASK_POLL_STATES, is_idle_standby_frame

if TYPE_CHECKING:
    from .device import DreameMowerDevice
    from .device_action_plan import DevicePlanEffect

TASK_DECISION_PROPERTIES = frozenset(
    {
        DreameMowerProperty.STATE,
        DreameMowerProperty.STATUS,
        DreameMowerProperty.TASK_STATUS,
        DreameMowerProperty.CLEANING_PAUSED,
    }
)
REMOTE_CONTROL_PROPERTIES = frozenset({
    DreameMowerProperty.ERROR,
    DreameMowerProperty.BATTERY_LEVEL,
    DreameMowerProperty.CHARGING_STATUS,
})
_ADDITIONAL_DRIVE_TASK_PROPERTIES = (
    TASK_DECISION_PROPERTIES - {DreameMowerProperty.STATE}
) | {DreameMowerProperty.RELOCATION_STATUS}
DRIVE_SAFETY_PROPERTIES = (
    _ADDITIONAL_DRIVE_TASK_PROPERTIES | REMOTE_CONTROL_PROPERTIES
) | {DreameMowerProperty.STATE}
_CHARGING_STATUS_KEY = "3.2"
_DRIVE_REALTIME_KEYS = (
    MOWER_STATE_PROPERTY_KEY,
    MOWER_RAW_STATUS_PROPERTY_KEY,
    MOWER_ERROR_PROPERTY_KEY,
    MOWER_BATTERY_PROPERTY_KEY,
    _CHARGING_STATUS_KEY,
)


@dataclass(slots=True)
class _LidaxPropertyRead:
    """Track when the request started relative to incoming mower telemetry."""

    requested_at: float = 0.0
    requested_monotonic: float = 0.0
    generation: int = -1

    def begin(self, device: "DreameMowerDevice") -> None:
        self.requested_at = time.time()
        self.requested_monotonic = time.monotonic()
        self.generation = device._mqtt_generation

    def newer_property(
        self, device: "DreameMowerDevice", key: str,
    ) -> dict[str, Any] | None:
        entry = device.realtime_properties.get(key, {})
        mqtt_received = entry.get("mqtt_received_monotonic")
        if isinstance(mqtt_received, int | float):
            return entry if mqtt_received >= self.requested_monotonic else None
        # Property-read cache entries are timestamped on the wall clock.
        last_seen = entry.get("last_seen")
        if isinstance(last_seen, int | float) and last_seen > self.requested_at:
            return entry
        return None


@dataclass(slots=True)
class LidaxVideoStateRead(_LidaxPropertyRead):
    """Keep the evidence for one LiDAX Ultra 1200 video refresh."""

    state: int | None = None
    task_evidence: dict[str, Any] | None = None

    def require_same_connection(self, device: "DreameMowerDevice") -> None:
        if self.generation != device._mqtt_generation:
            raise VideoStateEvidenceError(
                "Mower connection changed during video state refresh."
            )

    def conflicts_with_realtime(self, device: "DreameMowerDevice") -> bool:
        for key in (MOWER_STATE_PROPERTY_KEY, MOWER_RAW_STATUS_PROPERTY_KEY):
            entry = self.newer_property(device, key)
            if entry is None:
                continue
            if entry.get("code") not in (None, 0):
                return True
            value = entry.get("value")
            if key == MOWER_STATE_PROPERTY_KEY:
                if value != self.state:
                    return True
            elif not _is_lidax_outside_heartbeat(value):
                return True
        return False

    def matches_live_state(self, device: "DreameMowerDevice") -> bool:
        """Check the outside-station read while holding the device state lock."""
        return (
            self.generation == device._mqtt_generation
            and self.state is not None
            and device.data.get(DreameMowerProperty.STATE.value) == self.state
            and not self.conflicts_with_realtime(device)
        )

    def use_task_evidence(self, device: "DreameMowerDevice") -> bool:
        """Check the read and return whether the snapshot has fresh task evidence."""
        self.require_same_connection(device)
        if self.matches_live_state(device):
            return False
        if (
            self.task_evidence is not None
            and device._fresh_task_state is self.task_evidence
        ):
            return True
        raise VideoStateEvidenceError(
            "Fresh mower evidence changed during video state refresh."
        )


@dataclass(slots=True)
class LidaxRemoteControlRead(_LidaxPropertyRead):
    """Verify physical safety when the Ultra 1200 omits task flags."""

    state: int | None = None
    task_state_changed_at: float | None = None
    has_task_evidence: bool = False
    prepared_task_state: tuple[object, ...] | None = None
    fault_from_heartbeat: bool = False
    error_observed_at: float | None = None
    realtime_at_start: dict[str, dict[str, Any]] = field(default_factory=dict)

    def begin(self, device: "DreameMowerDevice") -> None:
        self.realtime_at_start = device.realtime_properties.copy()
        _LidaxPropertyRead.begin(self, device)

    def _safety_update(
        self, device: "DreameMowerDevice", key: str,
    ) -> dict[str, Any] | None:
        # A message received before the read can still change the applied
        # state during it. That can veto a move, but can't supply fresh evidence.
        entry = device.realtime_properties.get(key)
        if entry is not None and entry is not self.realtime_at_start.get(key):
            return entry
        return self.newer_property(device, key)

    @staticmethod
    def fault_rows(results: object) -> list[dict[str, Any]]:
        if not isinstance(results, list | tuple):
            return []
        return _property_rows(results, 2, 2, did=DreameMowerProperty.ERROR.value)

    def needs_fault_read(self, results: Sequence[Any]) -> bool:
        """Retry only an omitted or empty successful reading, never a fault."""
        if not results:
            return False
        rows = self.fault_rows(results)
        return not rows or (
            len(rows) == 1 and type(rows[0].get("code")) is int
            and rows[0].get("code") == 0
            and rows[0].get("value") is None
        )

    def _fresh_heartbeat(
        self, device: "DreameMowerDevice", results: Sequence[Any],
    ) -> object:
        """Return a heartbeat from this read or pushed since it started."""
        rows = _property_rows(results, 1, 1)
        if rows:
            return rows[0]["value"] if _successful_row(rows) else None
        entry = self.newer_property(device, MOWER_RAW_STATUS_PROPERTY_KEY) or {}
        if "mqtt_received_monotonic" in entry and entry.get("code") in (None, 0):
            return entry.get("value")
        return None

    def heartbeat_codes(
        self, device: "DreameMowerDevice", results: Sequence[Any],
    ) -> frozenset[int] | None:
        """Return current codes when the mower left out its fault property.

        An explicit 2.2 answer, including a failed one, is never replaced.
        """
        if not self.needs_fault_read(results):
            return None
        return lidax_heartbeat_codes(self._fresh_heartbeat(device, results))

    def without_empty_fault(self, results: Sequence[Any]) -> list[Any]:
        """Drop an empty 2.2 row so that it can't replace the cached value."""
        empty = self.fault_rows(results)
        return [row for row in results if row not in empty]

    def _heartbeat_fault_since_read(self, device: "DreameMowerDevice") -> bool:
        latest = device._heartbeat_codes
        if latest is not None and latest[0] >= self.requested_monotonic and latest[1]:
            # Another refresh can report a fault without any MQTT message.
            return True
        entry = self._safety_update(device, MOWER_RAW_STATUS_PROPERTY_KEY)
        if entry is None:
            return False
        codes = lidax_heartbeat_codes(entry.get("value"))
        return bool(codes) or (codes is None and self.fault_from_heartbeat)

    def with_fault_reply(
        self, device: "DreameMowerDevice", results: Sequence[Any], reply: object,
    ) -> list[Any]:
        """Replace an empty row without accepting unrelated telemetry."""
        if (
            isinstance(reply, list | tuple)
            and (not reply or self.needs_fault_read(reply))
            and self.heartbeat_codes(device, results) is not None
        ):
            return list(results)
        self.require_clear_fault(reply)
        if not isinstance(reply, list | tuple) or len(reply) != 1:
            raise RemoteControlStateEvidenceError(
                "Unexpected mower fault response (property 2.2)."
            )
        return [*self.without_empty_fault(results), reply[0]]

    def require_clear_fault(self, results: object) -> None:
        errors = self.fault_rows(results)
        if not _successful_row(errors) or type(errors[0].get("code")) is not int:
            if not errors:
                detail = "no reply"
            elif len(errors) > 1:
                detail = "duplicate replies"
            elif type(code := errors[0].get("code")) is not int:
                detail = "invalid result code"
            elif code:
                detail = f"result code {code}"
            else:
                detail = "empty value"
            raise RemoteControlStateEvidenceError(
                f"Fresh mower fault status was missing or ambiguous (2.2, {detail})."
            )
        if not lidax_clear_error(errors[0]["value"]):
            raise RemoteControlStateEvidenceError(
                "Fresh mower fault status did not permit manual drive."
            )

    def validate_response(self, device: "DreameMowerDevice", results: object) -> None:
        """Check newer pushes before the batch can overwrite them in either cache."""
        rows = results if isinstance(results, list | tuple) else []
        codes = lidax_heartbeat_codes(self._fresh_heartbeat(device, rows))
        omitted = self.needs_fault_read(rows)
        if codes is None or not omitted:
            self.require_clear_fault(results)
        if codes:
            names = ", ".join(
                f"{code} {mower_device_code_name(code, model=LIDAX_ULTRA_1200_MODEL)}"
                for code in sorted(codes)
            )
            raise RemoteControlStateEvidenceError(
                f"Fresh mower fault status did not permit manual drive (1.1, {names})."
            )
        if omitted:
            self.fault_from_heartbeat = True
            self.error_observed_at = device._error_observed_at
        states = _property_rows(
            results, 2, 1, did=DreameMowerProperty.STATE.value,
        ) if isinstance(results, list | tuple) else []
        if not _successful_row(states) or type(states[0]["value"]) is not int:
            raise RemoteControlStateEvidenceError(
                "Fresh mower state was missing or ambiguous."
            )
        if (
            self.generation != device._mqtt_generation
            or (device._task_state_changed_at or 0) > self.requested_at
            or self._newer_task_telemetry(device)
            or self._conflicts(device, states[0]["value"])
        ):
            raise RemoteControlStateEvidenceError(
                "Fresh mower telemetry conflicted with manual drive."
            )

    def record(self, device: "DreameMowerDevice", results: object) -> None:
        if (
            not isinstance(results, list | tuple)
            or self.generation != device._mqtt_generation
            or (device._task_state_changed_at or 0) > self.requested_at
        ):
            raise RemoteControlStateEvidenceError(
                "Mower state changed during manual-drive refresh."
            )

        def property_rows(prop: DreameMowerProperty) -> list[dict[str, Any]]:
            mapping = device.property_mapping[prop]
            return _property_rows(
                results, mapping["siid"], mapping["piid"], did=prop.value,
            )

        states = property_rows(DreameMowerProperty.STATE)
        battery = property_rows(DreameMowerProperty.BATTERY_LEVEL)
        charging = property_rows(DreameMowerProperty.CHARGING_STATUS)
        heartbeat = _property_rows(results, 1, 1)
        if not _successful_row(states):
            raise RemoteControlStateEvidenceError(
                "Fresh mower state was missing or ambiguous."
            )
        if len(heartbeat) > 1:
            raise RemoteControlStateEvidenceError(
                "Fresh mower heartbeat was ambiguous."
            )
        if len(battery) > 1 or (
            battery and battery[0].get("code") == 0
            and not _safe_drive_battery(battery[0].get("value"))
        ):
            raise RemoteControlStateEvidenceError(
                "Fresh mower battery level did not permit manual drive."
            )
        if len(charging) > 1 or (
            charging and charging[0].get("code") == 0
            and charging[0].get("value") != DreameMowerChargingStatus.NOT_CHARGING
        ):
            raise RemoteControlStateEvidenceError(
                "Fresh mower charging status did not permit manual drive."
            )
        state = states[0]["value"]
        allowed_states = {
            DreameMowerState.IDLE.value,
            DreameMowerState.PAUSED.value,
            DreameMowerState.REMOTE_CONTROL.value,
        }
        if not device.capability.new_state:
            allowed_states.add(DreameMowerStateOld.REMOTE_CONTROL.value)
        if not isinstance(state, int) or state not in allowed_states:
            raise RemoteControlStateEvidenceError(
                "Fresh mower state did not permit manual drive."
            )
        if _successful_row(heartbeat):
            outside_value = heartbeat[0]["value"]
        else:
            outside_value = self._fresh_heartbeat(device, ())
        if not _safe_drive_heartbeat(outside_value) or self._conflicts(device, state):
            raise RemoteControlStateEvidenceError(
                "Fresh mower telemetry did not confirm a safe outside-station state."
            )
        self.state = state

    def _conflicts(self, device: "DreameMowerDevice", state: int) -> bool:
        for key in _DRIVE_REALTIME_KEYS:
            entry = self._safety_update(device, key)
            if entry is None:
                continue
            if entry.get("code") not in (None, 0):
                return True
            value = entry.get("value")
            match key:
                case "2.1":
                    safe = value == state
                case "1.1":
                    safe = _safe_drive_heartbeat(value)
                case "2.2":
                    safe = lidax_clear_error(value)
                case "3.1":
                    safe = _safe_drive_battery(value)
                case _:
                    safe = value == DreameMowerChargingStatus.NOT_CHARGING
            if not safe:
                return True
        return False

    def _newer_task_telemetry(self, device: "DreameMowerDevice") -> bool:
        for prop in _ADDITIONAL_DRIVE_TASK_PROPERTIES:
            mapping = device.property_mapping.get(prop)
            if mapping is not None and self._safety_update(
                device, f"{mapping['siid']}.{mapping['piid']}",
            ) is not None:
                # Some task properties are received only in the realtime cache.
                return True
        return False

    def _task_state(self, device: "DreameMowerDevice") -> tuple[object, ...]:
        heartbeat = device.realtime_properties.get(MOWER_RAW_STATUS_PROPERTY_KEY, {})
        return (
            *(device.data.get(prop.value) for prop in DRIVE_SAFETY_PROPERTIES),
            heartbeat.get("value"),
        )

    def prepare(self, device: "DreameMowerDevice") -> None:
        if self.has_task_evidence:
            self.prepared_task_state = self._task_state(device)

    def still_safe(self, device: "DreameMowerDevice") -> bool:
        if (self.generation != device._mqtt_generation
                or self._newer_task_telemetry(device)
                or self._heartbeat_fault_since_read(device)
                or (self.fault_from_heartbeat
                    and self.error_observed_at != device._error_observed_at)):
            return False
        if self.state is None:
            latest_error = self._safety_update(device, MOWER_ERROR_PROPERTY_KEY)
            return (
                self.has_task_evidence
                and (
                    latest_error is None
                    or lidax_clear_error(latest_error.get("value"))
                )
                and not any(
                    (entry := self._safety_update(device, key)) is not None
                    and (
                        entry.get("code") not in (None, 0) or entry.get("value") is None
                    )
                    for key in _DRIVE_REALTIME_KEYS
                )
                and (self.prepared_task_state is None
                     or self.prepared_task_state == self._task_state(device))
            )
        battery = device.data.get(DreameMowerProperty.BATTERY_LEVEL.value)
        charging = device.data.get(DreameMowerProperty.CHARGING_STATUS.value)
        return (
            (device._task_state_changed_at or 0) <= (self.task_state_changed_at or 0)
            and device.data.get(DreameMowerProperty.STATE.value) == self.state
            and (
                # A cached code can outlive its fault.
                self.fault_from_heartbeat
                or lidax_clear_error(device.data.get(DreameMowerProperty.ERROR.value))
            )
            and (battery is None or _safe_drive_battery(battery))
            and charging in (
                None,
                DreameMowerChargingStatus.UNKNOWN,
                DreameMowerChargingStatus.NOT_CHARGING,
            )
            and not self._conflicts(device, self.state)
        )


def lidax_clear_error(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and (
        value == -1 or mower_device_code_name(value, model=LIDAX_ULTRA_1200_MODEL)
        == "no_device_code"
    )


def _safe_drive_battery(value: object) -> bool:
    return isinstance(value, int) and MIN_REMOTE_CONTROL_BATTERY_LEVEL <= value <= 100


def build_device_property_request(
    properties: Sequence[DreameMowerProperty],
    property_mapping: Mapping[DreameMowerProperty, Mapping[str, int]],
    known_properties: Mapping[int, object],
    *,
    ready: bool,
    require_fresh_state: bool,
    remote_control_read: bool = False,
) -> list[dict[str, int | str]]:
    """Select readable properties and preserve mandatory fresh-task evidence."""
    requests: list[dict[str, int | str]] = []
    for prop in properties:
        mapping = property_mapping.get(prop)
        if (
            mapping is not None
            and "aiid" not in mapping
            and (
                not ready
                or prop.value in known_properties
                or (require_fresh_state and prop in TASK_DECISION_PROPERTIES)
                or (remote_control_read and prop in REMOTE_CONTROL_PROPERTIES)
            )
        ):
            requests.append({"did": str(prop.value), **mapping})
    if require_fresh_state:
        # Current firmware carries task evidence in the native heartbeat. A
        # fresh read must request it even when no prior MQTT value was cached.
        requests.append({"did": "100001", "siid": 1, "piid": 1})
    return requests


def project_drive_state(
    device: "DreameMowerDevice",
    results: object,
    read: LidaxRemoteControlRead | None,
) -> "DreameMowerDevice":
    """Evaluate only drive telemetry, never property callbacks or effects."""
    if not isinstance(results, list | tuple):
        raise RemoteControlStateEvidenceError("Fresh mower state was unavailable.")
    from .device_plan_cleanup import _DevicePlanCleanup

    projected = copy.copy(device)
    projected._plan_cleanup = _DevicePlanCleanup()
    projected.data = device.data.copy()
    projected.status = copy.copy(device.status)
    projected.status._device = projected
    projected.realtime_properties = device.realtime_properties.copy()
    if read is not None:
        read.validate_response(device, results)
        record_response_heartbeat(projected, results, read.requested_monotonic)
        if read.fault_from_heartbeat:
            results = read.without_empty_fault(results)
    try:
        _record_fresh_property_evidence(projected, results)
    except DeviceUpdateFailedException:
        if read is None:
            raise RemoteControlStateEvidenceError(
                "Fresh mower task state was unavailable."
            ) from None
        read.record(device, results)
        read.task_state_changed_at = device._task_state_changed_at
    else:
        if read is not None:
            read.has_task_evidence = True
    for prop in DRIVE_SAFETY_PROPERTIES:
        mapping = device.property_mapping.get(prop)
        if mapping is None:
            continue
        rows = _property_rows(
            results, mapping["siid"], mapping["piid"], did=prop.value,
        )
        if len(rows) > 1:
            raise RemoteControlStateEvidenceError(
                "Fresh mower property was ambiguous."
            )
        if _successful_row(rows):
            projected.data[prop.value] = rows[0]["value"]
    return projected


def apply_device_property_response(
    device: "DreameMowerDevice",
    results: object,
    *,
    require_fresh_state: bool,
) -> bool:
    """Validate fresh task evidence before applying a device property response."""
    if require_fresh_state:
        with device._state_lock:
            received_at = _record_fresh_property_evidence(device, results)
            return device._handle_properties(results, received_at=received_at)
    return device._handle_properties(results)


def apply_device_property_response_plan(
    device: "DreameMowerDevice",
    results: object,
    *,
    require_fresh_state: bool,
    video_read: LidaxVideoStateRead | None = None,
    remote_read: LidaxRemoteControlRead | None = None,
    requested_monotonic: float | None = None,
    read_generation: int | None = None,
    received_monotonic: float | None = None,
) -> Generator["DevicePlanEffect", Any, bool]:
    """Apply the same validated response through the caller's transport driver.

    The driver owns the state lock for each step, releasing it across I/O.
    """
    if require_fresh_state:
        if remote_read is not None:
            # Complete task flags do not establish that the mower is fault-free.
            remote_read.validate_response(device, results)
            if remote_read.fault_from_heartbeat and isinstance(results, list | tuple):
                results = remote_read.without_empty_fault(results)
        try:
            received_at = _record_fresh_property_evidence(
                device, results, requested_monotonic, read_generation,
            )
        except DeviceUpdateFailedException:
            if remote_read is not None:
                remote_read.record(device, results)
                if remote_read._newer_task_telemetry(device):
                    raise RemoteControlStateEvidenceError(
                        "Newer mower task telemetry conflicted with manual drive."
                    ) from None
                received_at = time.time()
                remote_read.task_state_changed_at = received_at
                return (yield from device._handle_properties_plan(
                    results, received_at=received_at,
                    observed_monotonic=received_monotonic,
                ))
            if video_read is None:
                raise
            _record_lidax_video_state(device, results, video_read)
            return (yield from device._handle_properties_plan(
                results, observed_monotonic=received_monotonic,
            ))
        if video_read is not None:
            video_read.task_evidence = device._fresh_task_state
        if remote_read is not None:
            remote_read.has_task_evidence = True
        return (yield from device._handle_properties_plan(
            results, received_at=received_at, observed_monotonic=received_monotonic,
            authoritative_batch=True,
        ))
    return (yield from device._handle_properties_plan(
        results, observed_monotonic=received_monotonic,
    ))


def _record_fresh_property_evidence(
    device: "DreameMowerDevice",
    results: object,
    requested_monotonic: float | None = None,
    read_generation: int | None = None,
) -> float:
    """Record validated decision evidence while the caller owns the state lock."""
    evidence = require_fresh_task_properties(results, device.property_mapping)
    observed_at = time.time()
    device._fresh_task_state = {
        **copy.deepcopy(evidence),
        "received_at": observed_at,
        "requested_monotonic": requested_monotonic,
        "read_generation": read_generation,
        "fault_rows": copy.deepcopy(LidaxRemoteControlRead.fault_rows(results)),
    }
    _cache_property_heartbeat(device, evidence, observed_at)
    return observed_at


def record_response_heartbeat(
    device: "DreameMowerDevice", results: object, requested_monotonic: float,
) -> None:
    """Keep fault codes from a read unless a newer heartbeat was pushed.

    The request time is the earliest the mower can have sampled the frame, so a
    fault announced while the read was in flight stays newer.
    """
    if not isinstance(results, list | tuple):
        return
    rows = _property_rows(results, 1, 1)
    codes = lidax_heartbeat_codes(rows[0]["value"]) if _successful_row(rows) else None
    if codes is None:
        return
    # A fault on 2.2 in the same reply counts even if the frame omits it.
    codes |= {
        row["value"]
        for row in _property_rows(results, 2, 2, did=DreameMowerProperty.ERROR.value)
        if _successful_row([row])
        and type(row["value"]) is int
        and not lidax_clear_error(row["value"])
    }
    latest = device._heartbeat_codes
    if latest is None or latest[0] < requested_monotonic:
        device._heartbeat_codes = (requested_monotonic, codes)


def cache_polled_heartbeat(device: "DreameMowerDevice", results: object) -> None:
    """Refresh display telemetry without supplying command preflight evidence."""
    try:
        evidence = require_fresh_task_properties(results, device.property_mapping)
    except DeviceUpdateFailedException:
        # Some firmware only answers the individual state and battery reads.
        return
    _cache_property_heartbeat(device, evidence, time.time())


def _cache_property_heartbeat(
    device: "DreameMowerDevice", evidence: "_FreshTaskEvidence", observed_at: float,
) -> None:
    heartbeat = evidence.get("heartbeat")
    if heartbeat is not None:
        device.realtime_properties[MOWER_RAW_STATUS_PROPERTY_KEY] = {
            **copy.deepcopy(heartbeat),
            "source": "property_read",
            "received_at": observed_at,
            "last_seen": observed_at,
        }


class _FreshTaskEvidence(TypedDict, total=False):
    """Validated task evidence retained after a successful property read."""

    heartbeat: dict[str, Any]
    legacy_task_status: Any


def _successful_row(rows: Sequence[Mapping[str, Any]]) -> bool:
    return (
        len(rows) == 1 and rows[0].get("code") == 0 and rows[0].get("value") is not None
    )


def _property_rows(
    results: Sequence[object], siid: int, piid: int, *, did: int | None = None,
) -> list[dict[str, Any]]:
    return [
        row for row in results
        if isinstance(row, dict)
        and (
            (row.get("siid"), row.get("piid")) == (siid, piid)
            or (
                did is not None
                and "siid" not in row
                and "piid" not in row
                and str(row.get("did")) == str(did)
            )
        )
    ]


def _lidax_outside_heartbeat(value: object) -> DreameLawnMowerStatusBlob | None:
    """Recognize the two reported outside-station shapes without inferring a task."""
    heartbeat = decode_mower_status_blob(
        value, property_key=MOWER_RAW_STATUS_PROPERTY_KEY,
    )
    if (
        heartbeat is not None
        and heartbeat.frame_valid
        and heartbeat.length == 21
        and heartbeat.heartbeat_charging is False
        and heartbeat.raw[12:15] in {(1, 0xFF, 0x84), (3, 0xFF, 0x04)}
    ):
        return heartbeat
    return None


def _is_lidax_outside_heartbeat(value: object) -> bool:
    return _lidax_outside_heartbeat(value) is not None


def _safe_drive_heartbeat(value: object) -> bool:
    heartbeat = _lidax_outside_heartbeat(value)
    return (
        heartbeat is not None
        and _safe_drive_battery(heartbeat.candidate_battery_level)
        and lidax_heartbeat_codes(value) == frozenset()
    )


def _record_lidax_video_state(
    device: "DreameMowerDevice", results: object, read: LidaxVideoStateRead,
) -> None:
    """Require a current state reply plus physical evidence for video only."""
    if (
        device._task_state_changed_at is not None
        and device._task_state_changed_at > read.requested_at
    ):
        raise VideoStateEvidenceError("Mower state changed during the property read.")
    if not isinstance(results, list | tuple):
        raise VideoStateEvidenceError("Mower properties were not returned.")

    state_rows = _property_rows(results, 2, 1, did=DreameMowerProperty.STATE.value)
    if not _successful_row(state_rows):
        raise VideoStateEvidenceError("Fresh mower state was missing or ambiguous.")
    state = state_rows[0]["value"]
    # Legacy raw IDLE can normalize to PAUSED. The camera gate also checks
    # the normalized snapshot, including its docked and mapping flags.
    if not isinstance(state, int) or state not in {
        DreameMowerState.IDLE, DreameMowerState.PAUSED,
    }:
        raise VideoStateEvidenceError("Fresh mower state was neither idle nor paused.")

    heartbeat_rows = _property_rows(results, 1, 1)
    if len(heartbeat_rows) > 1:
        raise VideoStateEvidenceError("Fresh mower heartbeat was ambiguous.")
    if _successful_row(heartbeat_rows):
        heartbeat = heartbeat_rows[0]["value"]
    else:
        # A realtime frame can arrive while the property request is in
        # flight. An older frame cannot establish current dock position.
        realtime = device.realtime_properties.get(MOWER_RAW_STATUS_PROPERTY_KEY, {})
        mqtt_received = realtime.get("mqtt_received_monotonic")
        if (
            not isinstance(mqtt_received, int | float)
            or mqtt_received < read.requested_monotonic
            or realtime.get("code") not in (None, 0)
        ):
            raise VideoStateEvidenceError("No current mower heartbeat was returned.")
        heartbeat = realtime.get("value")
    if not _is_lidax_outside_heartbeat(heartbeat):
        raise VideoStateEvidenceError(
            "Heartbeat did not confirm the mower was outside."
        )
    read.state = state
    if read.conflicts_with_realtime(device):
        raise VideoStateEvidenceError("Newer mower telemetry conflicted with the read.")


def docked_idle_heartbeat_from_poll(
    results: object, *, model: str | None, requested_at: float,
) -> DreameLawnMowerStatusBlob | None:
    """Require matching station state and an unambiguous idle heartbeat."""
    if not isinstance(results, list | tuple):
        return None

    state_rows = _property_rows(results, 2, 1, did=DreameMowerProperty.STATE.value)
    if (
        not _successful_row(state_rows)
        or mower_state_key(state_rows[0]["value"], model=model)
        not in DOCKED_TASK_POLL_STATES
    ):
        return None
    heartbeat_rows = _property_rows(results, 1, 1)
    if not _successful_row(heartbeat_rows):
        return None
    heartbeat = decode_mower_status_blob(
        heartbeat_rows[0]["value"],
        source="docked_property_read",
        property_key=MOWER_RAW_STATUS_PROPERTY_KEY,
    )
    if heartbeat is None or not is_idle_standby_frame(heartbeat):
        return None
    # A realtime event received during the RPC may be newer than its sample.
    return replace(heartbeat, received_at=datetime.fromtimestamp(
        requested_at, UTC,
    ).isoformat())


def require_fresh_task_properties(
    results: object,
    property_mapping: Mapping[DreameMowerProperty, Mapping[str, int]],
) -> _FreshTaskEvidence:
    """Reject missing, failed or ambiguous task properties without changing caches."""
    if not isinstance(results, list | tuple):
        raise DeviceUpdateFailedException(
            "Fresh mower task properties were not returned."
        )
    successful: dict[DreameMowerProperty, dict[str, Any]] = {}
    for prop in TASK_DECISION_PROPERTIES:
        mapping = property_mapping.get(prop)
        if mapping is None:
            continue
        matches = _property_rows(
            results, mapping["siid"], mapping["piid"], did=prop.value,
        )
        if _successful_row(matches):
            successful[prop] = matches[0]
    heartbeat_rows = _property_rows(results, 1, 1)
    if _successful_row(heartbeat_rows):
        decoded = decode_mower_status_blob(
            heartbeat_rows[0]["value"],
            source="property_read",
            property_key=MOWER_RAW_STATUS_PROPERTY_KEY,
        )
        if (
            DreameMowerProperty.STATE in successful
            and decoded is not None
            and decoded.mowing_session_active is not None
            and decoded.task_resumable is not None
        ):
            return {"heartbeat": heartbeat_rows[0]}
    if successful.keys() == TASK_DECISION_PROPERTIES:
        task_row = successful[DreameMowerProperty.TASK_STATUS]
        return {"legacy_task_status": task_row["value"]}
    raise DeviceUpdateFailedException(
        "Fresh mower task properties were incomplete or rejected."
    )
