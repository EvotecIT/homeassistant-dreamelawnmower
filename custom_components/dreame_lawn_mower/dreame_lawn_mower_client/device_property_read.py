"""Fresh property evidence required before state-changing command decisions."""

import copy
import time
from collections.abc import Generator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypedDict

from .app_protocol import (
    MOWER_RAW_STATUS_PROPERTY_KEY,
    MOWER_STATE_PROPERTY_KEY,
    decode_mower_status_blob,
    mower_state_key,
)
from .device_types import DreameMowerProperty, DreameMowerState
from .exceptions import DeviceUpdateFailedException, DreameLawnMowerConnectionError
from .models import DreameLawnMowerStatusBlob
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


@dataclass(slots=True)
class LidaxVideoStateRead:
    """Keep the evidence for one LiDAX Ultra 1200 video refresh."""

    requested_at: float = 0.0
    generation: int = -1
    state: int | None = None
    heartbeat: dict[str, Any] | None = None
    task_evidence: dict[str, Any] | None = None

    def begin(self, device: "DreameMowerDevice") -> None:
        self.requested_at = time.time()
        self.generation = device._mqtt_generation

    def require_same_connection(self, device: "DreameMowerDevice") -> None:
        if self.generation != device._mqtt_generation:
            raise DreameLawnMowerConnectionError(
                "Mower connection changed during video state refresh."
            )

    def conflicts_with_realtime(self, device: "DreameMowerDevice") -> bool:
        for key, value in (
            (MOWER_STATE_PROPERTY_KEY, self.state),
            (
                MOWER_RAW_STATUS_PROPERTY_KEY,
                self.heartbeat["value"] if self.heartbeat is not None else None,
            ),
        ):
            entry = device.realtime_properties.get(key, {})
            last_seen = entry.get("last_seen")
            if (
                isinstance(last_seen, int | float)
                and last_seen > self.requested_at
                and entry.get("value") != value
            ):
                return True
        return False

    def prepare_snapshot(self, device: "DreameMowerDevice") -> bool:
        """Check the read and return whether the snapshot has fresh task evidence."""
        self.require_same_connection(device)
        if self.state is not None:
            if (
                self.heartbeat is not None
                and device.data.get(DreameMowerProperty.STATE.value) == self.state
                and not self.conflicts_with_realtime(device)
            ):
                entry = device.realtime_properties.get(
                    MOWER_RAW_STATUS_PROPERTY_KEY, {},
                )
                last_seen = entry.get("last_seen")
                if (
                    not isinstance(last_seen, int | float)
                    or last_seen <= self.requested_at
                ):
                    # Supersede an earlier docked heartbeat in subsequent
                    # snapshots too. This frame carries no task evidence.
                    _cache_read_heartbeat(device, self.heartbeat, self.requested_at)
                return False
        elif (
            self.task_evidence is not None
            and device._fresh_task_state is self.task_evidence
        ):
            return True
        raise DreameLawnMowerConnectionError(
            "Fresh mower evidence changed during video state refresh."
        )


def build_device_property_request(
    properties: Sequence[DreameMowerProperty],
    property_mapping: Mapping[DreameMowerProperty, Mapping[str, int]],
    known_properties: Mapping[int, object],
    *,
    ready: bool,
    require_fresh_state: bool,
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
            )
        ):
            requests.append({"did": str(prop.value), **mapping})
    if require_fresh_state:
        # Current firmware carries task evidence in the native heartbeat. A
        # fresh read must request it even when no prior MQTT value was cached.
        requests.append({"did": "100001", "siid": 1, "piid": 1})
    return requests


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
) -> Generator["DevicePlanEffect", Any, bool]:
    """Apply the same validated response through the caller's transport driver.

    The driver owns the state lock for each step, releasing it across I/O.
    """
    if require_fresh_state:
        try:
            received_at = _record_fresh_property_evidence(device, results)
        except DeviceUpdateFailedException:
            if video_read is None or not _record_lidax_video_state(
                device, results, video_read,
            ):
                raise
            return (yield from device._handle_properties_plan(results))
        if video_read is not None:
            video_read.task_evidence = device._fresh_task_state
        return (yield from device._handle_properties_plan(
            results, received_at=received_at,
        ))
    return (yield from device._handle_properties_plan(results))


def _record_fresh_property_evidence(
    device: "DreameMowerDevice",
    results: object,
) -> float:
    """Record validated decision evidence while the caller owns the state lock."""
    evidence = require_fresh_task_properties(results, device.property_mapping)
    observed_at = time.time()
    device._fresh_task_state = {
        **copy.deepcopy(evidence),
        "received_at": observed_at,
    }
    heartbeat = evidence.get("heartbeat")
    if heartbeat is not None:
        _cache_read_heartbeat(device, heartbeat, observed_at)
    return observed_at


def _cache_read_heartbeat(
    device: "DreameMowerDevice", heartbeat: dict[str, Any], observed_at: float,
) -> None:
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


def _record_lidax_video_state(
    device: "DreameMowerDevice", results: object, read: LidaxVideoStateRead,
) -> bool:
    """Accept the observed LiDAX Ultra 1200 frame for camera startup only."""
    if not isinstance(results, list | tuple):
        return False
    if (
        device._task_state_changed_at is not None
        and device._task_state_changed_at > read.requested_at
    ):
        return False

    state_rows = _property_rows(results, 2, 1, did=DreameMowerProperty.STATE.value)
    heartbeat_rows = _property_rows(results, 1, 1)
    if not _successful_row(state_rows) or not _successful_row(heartbeat_rows):
        return False
    state = state_rows[0]["value"]
    # Legacy raw IDLE can normalize to PAUSED. The camera gate also checks
    # the normalized snapshot, including its docked and mapping flags.
    if not isinstance(state, int) or state not in {
        DreameMowerState.IDLE, DreameMowerState.PAUSED,
    }:
        return False

    raw_heartbeat = heartbeat_rows[0]["value"]
    heartbeat = decode_mower_status_blob(
        raw_heartbeat, property_key=MOWER_RAW_STATUS_PROPERTY_KEY,
    )
    # The observed frame confirms that the mower is out of the station. Task
    # resumability is unknown and this reply is never stored as task evidence.
    if (
        heartbeat is not None
        and heartbeat.frame_valid
        and heartbeat.length == 21
        and heartbeat.heartbeat_charging is False
        and heartbeat.raw[12:15] == (1, 0xFF, 0x84)
    ):
        read.state = state
        read.heartbeat = heartbeat_rows[0]
        return not read.conflicts_with_realtime(device)
    return False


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
