"""Regression tests for mower-specific error meanings."""

from __future__ import annotations

import asyncio
import time
from threading import RLock
from types import SimpleNamespace

import pytest

from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
    device_code_semantics,
    device_plan_cleanup,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.app_protocol import (
    lidax_heartbeat_codes,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.client import (
    DreameLawnMowerClient,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.device import (
    DreameMowerDevice,
    DreameMowerDeviceStatus,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.device_action_plan import (  # noqa: E501
    run_device_plan,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.device_property_read import (  # noqa: E501
    record_response_heartbeat,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.models import (
    DreameLawnMowerSnapshot,
    descriptor_from_cloud_record,
    snapshot_from_device,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.notice_events import (
    MowerNoticeEventBuffer,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.types import (
    DreameMowerProperty,
    DreameMowerState,
)

MowerDeviceCodeTier = device_code_semantics.MowerDeviceCodeTier
mower_device_code_name = device_code_semantics.mower_device_code_name
mower_device_code_tier = device_code_semantics.mower_device_code_tier
mower_fault_active = device_code_semantics.mower_fault_active


@pytest.mark.parametrize(
    "model", ["dreame.mower.g2408", "dreame.mower.g2568a", "g2568d"]
)
def test_a2_startup_and_new_map_codes_preserve_versioned_app_meanings(
    model: str,
) -> None:
    assert mower_device_code_name(25, model=model) == "startup_or_map_data_error"
    # Keep the existing hard-fault policy until firmware behavior establishes
    # that the app's working-message presentation is safe to downgrade.
    assert mower_fault_active(25, model=model) is True
    assert mower_device_code_name(47, model=model) == "new_map_created"
    assert mower_device_code_tier(47, model=model) is MowerDeviceCodeTier.INFO
    assert mower_device_code_name(59, model=model) == "battery_temperature_too_low"


@pytest.mark.parametrize(
    ("model", "code", "name", "tier"),
    [
        ("dreame.mower.q2501a", 19, "left_front_drive_wheel_error", "error"),
        ("dreame.mower.g2541e", 19, "left_front_drive_wheel_error", "error"),
        ("dreame.mower.q2501c", 45, "right_front_drive_wheel_error", "error"),
        ("dreame.mower.g2541g", 45, "right_front_drive_wheel_error", "error"),
        ("dreame.mower.q2501a", 39, "edge_blades_worn", "attention"),
        ("dreame.mower.g2541e", 39, "camera_dirty", "alert"),
        ("dreame.mower.q2501a", 46, "boundary_detection_completed", "info"),
        ("dreame.mower.g2541e", 46, "right_blade_disc_blocked", "error"),
        ("dreame.mower.q2501a", 47, "edge_blade_disc_blocked", "error"),
        ("dreame.mower.g2541e", 47, "new_map_created", "info"),
    ],
)
def test_a3_catalog_keeps_front_wheel_and_cutter_meanings_family_specific(
    model: str, code: int, name: str, tier: str
) -> None:
    assert mower_device_code_name(code, model=model) == name
    assert mower_device_code_tier(code, model=model) == tier


@pytest.mark.parametrize(
    ("model", "code", "name"),
    [
        ("dreame.mower.p2255", 19, "emergency_stop_pressed"),
        ("dreame.mower.g2422", 73, "robot_lifted"),
        ("dreame.mower.g2540d", 19, "location_lost"),
        ("mova.mower.g2529c", 55, "cannot_start_low_battery"),
        ("mova.mower.g2408", 25, "map_file_damaged"),
        ("other.mower.q2501a", 47, "new_map_created"),
        ("dreame.vacuum.q2501a", 47, "new_map_created"),
    ],
)
def test_app_catalog_preserves_unverified_firmware_and_other_brand_semantics(
    model: str, code: int, name: str
) -> None:
    assert mower_device_code_name(code, model=model) == name


class _ErrorDevice:
    def __init__(
        self,
        code: int | None,
        inherited_name: str,
        *,
        state: str = "PAUSED",
    ) -> None:
        self.available = True
        self.device_connected = True
        self.cloud_connected = True
        self.status = SimpleNamespace(
            state=SimpleNamespace(name=state),
            state_name=state.lower(),
            task_status=None,
            task_status_name="unknown",
            error=SimpleNamespace(value=code),
            error_name=inherited_name,
            has_error=code not in (None, -1),
            battery_level=80,
            paused=True,
            returning=False,
            docked=False,
            running=False,
            scheduled_clean=False,
            shortcut_task=False,
            cleaning_mode=None,
            cleaning_mode_name="unknown",
            attributes={"error": inherited_name, "started": True},
        )
        self.info = SimpleNamespace(
            firmware_version="test",
            hardware_version="test",
            raw={},
        )
        self.capability = SimpleNamespace(list=[])
        self.unknown_properties = {}
        self.realtime_properties = {}
        self.last_realtime_message = None
        self._error_code = code

    def get_property(self, property_key: object) -> int | None:
        if getattr(property_key, "name", None) == "ERROR":
            return self._error_code
        return None


def _snapshot(
    code: int | None,
    inherited_name: str,
    *,
    realtime_error_code: int | None = None,
    realtime_error_last_seen: float | None = None,
    realtime_state_last_seen: float | None = None,
    state: str = "PAUSED",
    model: str = "dreame.mower.g2408",
    account_type: str = "dreame",
    previous_snapshot: DreameLawnMowerSnapshot | None = None,
    heartbeat: tuple[list[int], float] | None = None,
) -> DreameLawnMowerSnapshot:
    descriptor = descriptor_from_cloud_record(
        {"did": "test", "model": model, "name": "Mower"},
        account_type=account_type,
        country="eu",
    )
    assert descriptor is not None
    device = _ErrorDevice(code, inherited_name, state=state)
    if realtime_error_code is not None:
        device.realtime_properties["2.2"] = {
            "value": realtime_error_code,
            "last_seen": realtime_error_last_seen,
        }
    if realtime_state_last_seen is not None:
        device.realtime_properties["2.1"] = {
            "value": state,
            "last_seen": realtime_state_last_seen,
        }
    if heartbeat is not None:
        codes = lidax_heartbeat_codes(heartbeat[0])
        device._heartbeat_codes = None if codes is None else (heartbeat[1], codes)
        device._error_observed_at = 100.0
    return snapshot_from_device(
        descriptor,
        device,
        previous_snapshot=previous_snapshot,
    )


@pytest.mark.parametrize(
    ("model", "cover_bit", "seen_at", "tail", "active"),
    [
        ("mova.mower.g2529d", False, 200.0, 0, False),
        ("mova.mower.g2529d", True, 200.0, 0, True),
        ("mova.mower.g2529d", False, 50.0, 0, True),
        ("mova.mower.g2529d", False, 200.0, 1, True),
        ("mova.mower.g2529c", False, 200.0, 0, True),
    ],
)
def test_lidax_heartbeat_clears_only_an_older_fault_it_no_longer_reports(
    model: str, cover_bit: bool, seen_at: float, tail: int, active: bool,
) -> None:
    # Frame from #338: the cover was closed, but 2.2 still held yesterday's 73.
    frame = [206, *[0] * 10, 97, 1, 255, 132, 0, 252, 197, 127, tail, 206]
    frame[10] = 0b10 if cover_bit else 0
    snapshot = _snapshot(
        73, "top_cover_open", model=model, account_type="mova", state="IDLE",
        realtime_error_code=73, realtime_error_last_seen=100.0,
        heartbeat=(frame, seen_at),
    )

    assert (snapshot.activity == "error") is active
    assert snapshot.error_code == (73 if active else None)
    assert snapshot.realtime_error_code == 73


def test_lidax_fault_follows_heartbeats_across_snapshots(monkeypatch) -> None:
    device = DreameMowerDevice("Garden", "host", "token")
    device._ready = True
    device.info = SimpleNamespace(
        model="mova.mower.g2529d", firmware_version="test",
        hardware_version="test", raw={},
    )
    descriptor = descriptor_from_cloud_record(
        {"did": "test", "model": "mova.mower.g2529d", "name": "Mower"},
        account_type="mova", country="eu",
    )
    assert descriptor is not None
    updates: list[None] = []
    monkeypatch.setattr(device, "schedule_update", lambda *_: None)
    monkeypatch.setattr(device, "_property_changed", lambda: updates.append(None))
    # Wall time runs backwards; only the order of receipt may count.
    wall = iter(range(1000, 0, -1))
    monkeypatch.setattr(time, "time", lambda: float(next(wall)))
    clear = [206, *[0] * 10, 97, 1, 255, 132, 0, 252, 197, 127, 0, 206]
    cover_open = [*clear[:10], 0b10, *clear[11:]]
    snapshot = None

    def receive(piid: tuple[int, int], value: object) -> tuple[bool, bool]:
        nonlocal snapshot
        updates.clear()
        device._message_callback({
            "method": "properties_changed",
            "params": [{"siid": piid[0], "piid": piid[1], "value": value}],
        })
        snapshot = snapshot_from_device(
            descriptor, device, previous_snapshot=snapshot,
        )
        return snapshot.error_code == 73, bool(updates)

    receive((2, 1), 2)
    assert receive((2, 2), 73) == (True, True)
    receive((2, 1), 2)
    # Each change of verdict must reach Home Assistant; repeats must not.
    assert receive((1, 1), clear) == (False, True)
    assert receive((1, 1), clear) == (False, False)
    assert receive((1, 1), cover_open) == (True, True)
    assert receive((1, 1), cover_open) == (True, False)
    assert receive((1, 1), cover_open) == (True, False)
    assert receive((1, 1), clear) == (False, True)
    # Another fault keeps the error; an informational code doesn't.
    emergency_stop = [*clear[:3], 128, *clear[4:]]
    idle_timeout = [*clear[:9], 128, *clear[10:]]
    assert lidax_heartbeat_codes(emergency_stop) == {23}
    assert lidax_heartbeat_codes(idle_timeout) == {71}
    assert receive((1, 1), emergency_stop)[0]
    assert receive((1, 1), idle_timeout) == (False, True)
    # The same code announced again is new, although its value is unchanged.
    assert receive((2, 2), 73) == (True, True)
    assert receive((1, 1), clear) == (False, True)

    def fault_row(observed: float, code: int = 73) -> None:
        run_device_plan(device, device._handle_properties_plan(
            [{"did": str(DreameMowerProperty.ERROR.value), "siid": 2, "piid": 2,
              "code": 0, "value": code}],
            observed_monotonic=observed,
        ))

    def heartbeat_row(frame: list[int], requested: float) -> None:
        record_response_heartbeat(
            device, [{"siid": 1, "piid": 1, "code": 0, "value": frame}], requested,
        )

    # A read is ordered by its own times, not by when it is applied.
    pushed = device._heartbeat_codes[0]
    announced = device._error_observed_at
    fault_row(announced - 1, 23)
    fault_row(announced - 1, -1)
    assert device.data[DreameMowerProperty.ERROR.value] == 73
    assert device._error_observed_at == announced
    between = (announced + pushed) / 2
    fault_row(between)
    assert device._error_observed_at == between
    heartbeat_row(cover_open, pushed - 1)
    assert device._cached_fault_cleared()
    device._remember_realtime_property(
        {"siid": 1, "piid": 1, "value": clear[:5]}, None,
        mqtt_received_monotonic=pushed + 0.5,
    )
    heartbeat_row(clear, pushed + 0.25)
    assert not device._cached_fault_cleared()
    heartbeat_row(cover_open, pushed + 1)
    assert not device._cached_fault_cleared()
    # A queued message can be applied after a newer read.
    device._remember_realtime_property(
        {"siid": 1, "piid": 1, "value": clear}, None,
        mqtt_received_monotonic=pushed,
    )
    assert not device._cached_fault_cleared()
    heartbeat_row(clear, pushed + 2)
    assert device._cached_fault_cleared()
    fault_row(pushed + 3)
    assert not device._cached_fault_cleared()
    heartbeat_row(clear, pushed + 4)
    assert device._cached_fault_cleared()
    # A clear frame from the previous connection is no longer evidence.
    device._apply_connected_callback()
    assert not device._cached_fault_cleared()


@pytest.mark.parametrize(
    ("model", "code", "name", "is_fault"),
    [
        ("dreame.mower.g2568a", 25, "startup_or_map_data_error", True),
        ("dreame.mower.g2408", 47, "new_map_created", False),
        ("dreame.mower.q2501c", 47, "edge_blade_disc_blocked", True),
        ("dreame.mower.g2541g", 46, "right_blade_disc_blocked", True),
        ("dreame.mower.g2541g", 47, "new_map_created", False),
    ],
)
def test_versioned_family_codes_reach_status_and_snapshot_consumers(
    model: str, code: int, name: str, is_fault: bool
) -> None:
    device = SimpleNamespace(
        info=SimpleNamespace(model=model),
        capability=SimpleNamespace(new_state=True),
    )
    device.get_property = lambda prop: (
        code if prop is DreameMowerProperty.ERROR else None
    )
    status = DreameMowerDeviceStatus(device)
    assert status.error_name == name
    assert status.has_error is is_fault

    snapshot = _snapshot(code, "vacuum_error", model=model)
    assert snapshot.raw_error_code == code
    if is_fault:
        assert snapshot.activity == "error"
        assert snapshot.error_code == code
        assert snapshot.error_name == name
        assert snapshot.status_notice_code is None
    else:
        assert snapshot.activity == "paused"
        assert snapshot.error_code is None
        assert snapshot.status_notice_code == code
        assert snapshot.status_notice_name == name


@pytest.mark.parametrize(
    ("code", "inherited_name", "expected"),
    [
        (2, "cliff", "Mower stuck"),
        (23, "heart", "Emergency stop pressed"),
        (59, "no_go_zone", "Battery temperature too low"),
    ],
)
def test_mower_fault_codes_override_vacuum_labels(
    code: int,
    inherited_name: str,
    expected: str,
) -> None:
    snapshot = _snapshot(code, inherited_name)

    assert snapshot.activity == "error"
    assert snapshot.error_code == code
    assert snapshot.error_display == expected


def test_a2_3000_uses_a2_maintenance_point_notice_catalog() -> None:
    snapshot = _snapshot(
        75,
        "unknown",
        realtime_error_code=75,
        model="dreame.mower.g2568d",
    )

    assert snapshot.error_code is None
    assert snapshot.status_notice_code == 75
    assert snapshot.status_notice_name == "maintenance_point_reached"
    assert snapshot.status_notice_display == "Maintenance point reached"


def test_realtime_start_notice_retains_event_time_for_session_identity() -> None:
    snapshot = _snapshot(
        53,
        "unknown",
        realtime_error_code=53,
        realtime_error_last_seen=123.5,
        realtime_state_last_seen=120.0,
        state="MOWING",
    )

    assert snapshot.status_notice_name == "scheduled_mowing_started"
    assert snapshot.status_notice_event_at == 123.5
    assert snapshot.state_event_at == 120.0


@pytest.mark.parametrize(
    ("code", "inherited_name", "state", "expected_activity", "expected_notice"),
    [
        (53, "unknown", "MOWING", "mowing", "Scheduled mowing started"),
        (54, "edge", "RETURNING", "returning", "Low battery returning"),
        (54, "edge", "CHARGING", "docked", "Low battery returning"),
        (
            56,
            "laser",
            "RETURNING",
            "returning",
            "Bad weather protection active",
        ),
        (56, "laser", "CHARGING", "docked", "Bad weather protection active"),
    ],
)
def test_mower_operating_conditions_are_not_hard_errors(
    code: int,
    inherited_name: str,
    state: str,
    expected_activity: str,
    expected_notice: str,
) -> None:
    snapshot = _snapshot(
        code,
        inherited_name,
        realtime_error_code=code,
        state=state,
    )

    assert snapshot.activity == expected_activity
    assert snapshot.error_code is None
    assert snapshot.error_name is None
    assert snapshot.error_text is None
    assert snapshot.error_display is None
    assert snapshot.error_source is None
    assert snapshot.status_notice_code == code
    assert snapshot.status_notice_display == expected_notice
    assert snapshot.status_notice_source == "status"
    assert snapshot.raw_error_code == code
    assert snapshot.realtime_error_code == code


@pytest.mark.parametrize(
    ("status_code", "realtime_code", "expected_source"),
    [
        (27, None, "status"),
        (27, 27, "status"),
        (None, 27, "realtime_property_2.2"),
    ],
)
@pytest.mark.parametrize(
    "model", ["dreame.mower.q2501a", "mova.mower.g2529b", "mova.mower.g2529c"]
)
def test_human_detection_is_a_notice_while_confirmed_model_keeps_mowing(
    status_code: int | None,
    realtime_code: int | None,
    expected_source: str,
    model: str,
) -> None:
    snapshot = _snapshot(
        status_code,
        "infrared_shielding",
        realtime_error_code=realtime_code,
        state="MOWING",
        model=model,
    )

    assert snapshot.state == "mowing"
    assert snapshot.activity == "mowing"
    assert snapshot.error_code is None
    assert snapshot.error_name is None
    assert snapshot.error_display is None
    assert snapshot.error_source is None
    assert snapshot.status_notice_code == 27
    assert snapshot.status_notice_name == "human_detected"
    assert snapshot.status_notice_display == "Human detected"
    assert snapshot.status_notice_tier == "attention"
    assert snapshot.status_notice_source == expected_source
    assert snapshot.raw_error_code == status_code
    assert snapshot.realtime_error_code == realtime_code


@pytest.mark.parametrize("state", ["PAUSED", "ERROR", "MONITORING_PAUSED"])
@pytest.mark.parametrize(
    "model", ["dreame.mower.q2501a", "mova.mower.g2529b", "mova.mower.g2529c"]
)
def test_human_detection_remains_a_fault_when_confirmed_model_is_halted(
    state: str,
    model: str,
) -> None:
    snapshot = _snapshot(
        27,
        "infrared_shielding",
        realtime_error_code=27,
        state=state,
        model=model,
    )

    assert snapshot.activity == "error"
    assert snapshot.error_code == 27
    assert snapshot.error_name == "human_detected"
    assert snapshot.error_display == "Human detected"
    assert snapshot.error_source == "status"
    assert snapshot.status_notice_code is None
    assert snapshot.raw_error_code == 27
    assert snapshot.realtime_error_code == 27


@pytest.mark.parametrize(
    "state",
    [
        "SPOT_CLEANING",
        "CLEAN_SUMMON",
        "SECOND_CLEANING",
        "SHORTCUT",
        "REMOTE_CONTROL",
        "HUMAN_FOLLOWING",
        "MONITORING",
    ],
)
@pytest.mark.parametrize(
    "model", ["dreame.mower.q2501a", "mova.mower.g2529b", "mova.mower.g2529c"]
)
def test_human_detection_preserves_special_mowing_activity(state, model):
    snapshot = _snapshot(27, "infrared_shielding", state=state, model=model)
    assert snapshot.activity == "mowing"
    assert snapshot.error_code is None
    assert snapshot.status_notice_code == 27


@pytest.mark.parametrize(
    "model",
    [
        "dreame.mower.p2255",
        "dreame.mower.x1234",
    ],
)
def test_human_detection_while_mowing_remains_a_fault_on_other_models(
    model: str,
) -> None:
    snapshot = _snapshot(
        27,
        "infrared_shielding",
        realtime_error_code=27,
        state="MOWING",
        model=model,
    )

    assert snapshot.activity == "error"
    assert snapshot.error_code == 27
    assert snapshot.error_name == "human_detected"
    assert snapshot.error_display == "Human detected"
    assert snapshot.status_notice_code is None


def test_snapshot_retains_occurrences_without_treating_redelivery_as_a_new_notice():
    descriptor = descriptor_from_cloud_record(
        {"did": "test", "model": "mova.mower.g2529b", "name": "Mower"},
        account_type="mova",
        country="eu",
    )
    device = _ErrorDevice(27, "infrared_shielding", state="MOWING")
    device._notice_events = MowerNoticeEventBuffer()
    device._notice_events.record(received_at=100, message_id=11)
    device.realtime_properties["2.2"] = {"value": 27, "last_seen": 200}
    snapshot = snapshot_from_device(descriptor, device)
    assert snapshot.status_notice_event_at == 100
    assert snapshot.notification_events == device._notice_events.events
    device._notice_events.record(received_at=300, message_id=12)
    assert len(snapshot.notification_events) == 1
    assert len(snapshot_from_device(descriptor, device).notification_events) == 2


def test_mower_native_name_replaces_vacuum_name() -> None:
    snapshot = _snapshot(1, "drop")

    assert snapshot.activity == "error"
    assert snapshot.error_name == "robot_tilted"
    assert snapshot.error_text is None
    assert snapshot.error_display == "Robot tilted"


@pytest.mark.parametrize(
    ("state", "expected_activity"),
    [
        ("MOWING", "mowing"),
        ("RETURNING", "returning"),
        ("CHARGING", "docked"),
    ],
)
def test_operational_state_releases_stale_fault_code(
    state: str,
    expected_activity: str,
) -> None:
    fault = _snapshot(0, "drop")
    recovered = _snapshot(
        0,
        "drop",
        state=state,
        previous_snapshot=fault,
    )

    assert fault.activity == "error"
    assert recovered.activity == expected_activity
    assert recovered.error_code is None
    assert recovered.error_name is None
    assert recovered.error_display is None
    assert recovered.error_source is None
    assert recovered.raw_error_code == 0
    assert recovered.realtime_error_code is None


def test_operational_state_releases_stale_realtime_only_fault() -> None:
    fault = _snapshot(0, "drop")
    snapshot = _snapshot(
        None,
        "",
        realtime_error_code=0,
        realtime_error_last_seen=100,
        realtime_state_last_seen=200,
        state="MOWING",
        previous_snapshot=fault,
    )

    assert snapshot.activity == "mowing"
    assert snapshot.error_code is None
    assert snapshot.error_display is None
    assert snapshot.error_source is None
    assert snapshot.raw_error_code is None
    assert snapshot.realtime_error_code == 0


def test_recovered_fault_stays_released_across_repeated_refreshes() -> None:
    fault = _snapshot(0, "drop")
    recovered = _snapshot(
        0,
        "drop",
        state="MOWING",
        previous_snapshot=fault,
    )
    repeated = _snapshot(
        0,
        "drop",
        state="MOWING",
        previous_snapshot=recovered,
    )

    assert recovered.activity == "mowing"
    assert repeated.activity == "mowing"
    assert repeated.error_code is None
    assert repeated.raw_error_code == 0


@pytest.mark.parametrize(
    ("state_last_seen", "error_last_seen"),
    [
        (None, None),
        (100, 100),
        (100, 200),
    ],
)
def test_fresh_realtime_fault_overrides_operational_state(
    state_last_seen: float | None,
    error_last_seen: float | None,
) -> None:
    fault = _snapshot(0, "drop")
    snapshot = _snapshot(
        None,
        "",
        realtime_error_code=0,
        realtime_error_last_seen=error_last_seen,
        realtime_state_last_seen=state_last_seen,
        state="MOWING",
        previous_snapshot=fault,
    )

    assert snapshot.activity == "error"
    assert snapshot.error_code == 0
    assert snapshot.error_display == "Robot lifted"
    assert snapshot.error_source == "realtime_property_2.2"


def test_newer_operational_event_releases_realtime_fault_seen_while_mowing() -> None:
    fresh_fault = _snapshot(
        None,
        "",
        realtime_error_code=0,
        realtime_error_last_seen=200,
        realtime_state_last_seen=100,
        state="MOWING",
    )
    recovered = _snapshot(
        None,
        "",
        realtime_error_code=0,
        realtime_error_last_seen=200,
        realtime_state_last_seen=300,
        state="MOWING",
        previous_snapshot=fresh_fault,
    )

    assert fresh_fault.activity == "error"
    assert recovered.activity == "mowing"
    assert recovered.error_code is None
    assert recovered.realtime_error_code == 0


def test_newer_realtime_fault_relatches_after_recovery() -> None:
    fault = _snapshot(0, "drop")
    recovered = _snapshot(
        None,
        "",
        realtime_error_code=0,
        realtime_error_last_seen=100,
        realtime_state_last_seen=200,
        state="MOWING",
        previous_snapshot=fault,
    )
    relatched = _snapshot(
        None,
        "",
        realtime_error_code=0,
        realtime_error_last_seen=300,
        realtime_state_last_seen=200,
        state="MOWING",
        previous_snapshot=recovered,
    )

    assert recovered.activity == "mowing"
    assert relatched.activity == "error"
    assert relatched.error_code == 0
    assert relatched.error_source == "realtime_property_2.2"


def test_fresh_bare_error_flag_is_not_mistaken_for_suppression() -> None:
    descriptor = descriptor_from_cloud_record(
        {"did": "test", "model": "dreame.mower.g2408", "name": "Mower"},
        account_type="dreame",
        country="eu",
    )
    assert descriptor is not None
    healthy = _snapshot(None, "", state="CHARGING")
    device = _ErrorDevice(None, "", state="CHARGING")
    device.status.has_error = True

    snapshot = snapshot_from_device(
        descriptor,
        device,
        previous_snapshot=healthy,
    )

    assert snapshot.activity == "error"
    assert snapshot.error_code is None
    assert snapshot.error_source == "status"


def test_client_carries_fault_state_into_recovery_reconciliation() -> None:
    descriptor = descriptor_from_cloud_record(
        {"did": "test", "model": "dreame.mower.g2408", "name": "Mower"},
        account_type="dreame",
        country="eu",
    )
    assert descriptor is not None
    fault = _snapshot(0, "drop")
    device = _ErrorDevice(0, "drop", state="MOWING")
    client = object.__new__(DreameLawnMowerClient)
    client._runtime_geometry_lock = RLock()
    device._state_lock = RLock()
    device._plan_cleanup = device_plan_cleanup._DevicePlanCleanup()
    client._closing = False
    client._device = device
    client._ensure_device = lambda **kwargs: device
    client._async_cloud_read = lambda read: read(None)
    client._descriptor = descriptor
    client._latest_snapshot = fault
    async def update_device():
        return device

    client._async_update_device = update_device
    async def no_cloud_presence():
        return None

    client.async_get_status_blob = no_cloud_presence
    client._async_get_cached_cloud_device_info = no_cloud_presence

    recovered = asyncio.run(client.async_refresh())
    repeated = asyncio.run(client.async_refresh())

    assert recovered.activity == "mowing"
    assert recovered.error_code is None
    assert repeated.activity == "mowing"
    assert repeated.error_code is None
    assert client._latest_snapshot is repeated


def test_remote_control_support_reuses_recovered_fault_context() -> None:
    descriptor = descriptor_from_cloud_record(
        {"did": "test", "model": "dreame.mower.g2408", "name": "Mower"},
        account_type="dreame",
        country="eu",
    )
    assert descriptor is not None
    fault = _snapshot(0, "drop")
    device = _ErrorDevice(0, "drop", state="CHARGING")
    device.property_mapping = {
        DreameMowerProperty.REMOTE_CONTROL: {"siid": 4, "piid": 15}
    }
    device.status.status = None
    device.status.fast_mapping = False
    device._remote_control = False
    client = object.__new__(DreameLawnMowerClient)
    client._runtime_geometry_lock = RLock()
    client._descriptor = descriptor
    client._latest_snapshot = fault
    client._ensure_device = lambda: device

    support = client._sync_get_remote_control_support(refresh=False)

    assert support.supported is True
    assert support.state_safe is True
    assert support.state_block_reason is None
    assert client._latest_snapshot.activity == "docked"
    assert client._latest_snapshot.error_code is None


def test_recoverable_alert_does_not_latch_error() -> None:
    snapshot = _snapshot(31, "left_wheell_speed")

    assert snapshot.activity == "paused"
    assert snapshot.error_code is None
    assert snapshot.error_name is None
    assert snapshot.status_notice_code == 31
    assert snapshot.status_notice_name == "return_to_station_failed"
    assert snapshot.status_notice_display == "Return to station failed"
    assert snapshot.status_notice_tier == "alert"


def test_unknown_numeric_code_is_visible_without_becoming_a_vacuum_error() -> None:
    snapshot = _snapshot(999, "return_to_charge_failed")

    assert snapshot.activity == "paused"
    assert snapshot.error_code is None
    assert snapshot.error_display is None
    assert snapshot.status_notice_code == 999
    assert snapshot.status_notice_name == "unknown_mower_device_code_999"
    assert snapshot.status_notice_tier == "unknown"


def test_unknown_numeric_code_uses_explicit_mower_error_state_as_fallback() -> None:
    snapshot = _snapshot(999, "return_to_charge_failed", state="ERROR")

    assert snapshot.activity == "error"
    assert snapshot.error_code == 999
    assert snapshot.error_name == "unknown_mower_device_code_999"
    assert snapshot.error_display == "Unknown mower device code 999"
    assert snapshot.status_notice_code is None


def test_model_overrides_prevent_cross_model_code_guesses() -> None:
    assert mower_device_code_name(0, model="dreame.mower.g2540d") == "robot_lifted"
    assert mower_fault_active(0, model="dreame.mower.g2540d") is True
    assert mower_device_code_name(0) == "no_device_code"
    assert mower_fault_active(0) is False
    assert (
        mower_device_code_name(0, model="dreame.mower.g2408")
        == "robot_lifted"
    )
    assert mower_fault_active(0, model="dreame.mower.g2408") is True
    assert (
        mower_device_code_name(19, model="dreame.mower.p2255")
        == "emergency_stop_pressed"
    )
    assert (
        mower_device_code_name(0, model="mova.mower.g2529c")
        == "robot_lifted"
    )
    assert mower_fault_active(0, model="mova.mower.g2529c") is True
    for model in (
        "mova.mower.g2529f",
        "g2529f",
        "mova.mower.g2584a",
        "g2584a",
    ):
        assert mower_device_code_name(0, model=model) == "robot_lifted"
        assert mower_fault_active(0, model=model) is True
        assert mower_device_code_name(55, model=model) == "cannot_start_low_battery"
        assert mower_fault_active(55, model=model) is True
    assert (
        mower_device_code_name(0, model="mova.mower.x1234")
        == "no_device_code"
    )
    assert mower_fault_active(0, model="mova.mower.x1234") is False


@pytest.mark.parametrize("model", ["mova.mower.g2529c", "g2529f", "mova.mower.g2584a"])
@pytest.mark.parametrize(
    ("code", "name"),
    [
        (74, "patrol_task_completed"),
        (75, "maintenance_point_reached"),
        (76, "maintenance_point_unreachable"),
        (77, "error_while_going_to_maintenance_point"),
    ],
)
def test_mova_patrol_and_maintenance_point_notices(
    model: str, code: int, name: str
) -> None:
    assert mower_device_code_name(code, model=model) == name
    assert mower_device_code_tier(code, model=model) is MowerDeviceCodeTier.ATTENTION
    assert mower_fault_active(code, model=model) is False


def test_viax_250_uses_shared_codes_without_unverified_model_overrides() -> None:
    assert (
        mower_device_code_name(4, model="mova.mower.g2552")
        == "left_drive_wheel_error"
    )
    assert mower_fault_active(4, model="mova.mower.g2552") is True
    assert mower_device_code_name(0, model="mova.mower.g2552") == "no_device_code"
    assert mower_fault_active(0, model="mova.mower.g2552") is False


@pytest.mark.parametrize(
    ("code", "name", "tier"),
    [
        (74, "patrol_task_completed", MowerDeviceCodeTier.ATTENTION),
        (75, "maintenance_point_reached", MowerDeviceCodeTier.ATTENTION),
        (76, "maintenance_point_unreachable", MowerDeviceCodeTier.ATTENTION),
        (77, "error_while_going_to_maintenance_point", MowerDeviceCodeTier.ATTENTION),
        (80, "lidar_cooling", MowerDeviceCodeTier.INFO),
    ],
)
def test_a2_app_codes_keep_their_model_specific_meanings(
    code: int, name: str, tier: MowerDeviceCodeTier
) -> None:
    assert mower_device_code_name(code, model="dreame.mower.g2408") == name
    assert mower_device_code_tier(code, model="dreame.mower.g2408") is tier
    assert mower_fault_active(code, model="dreame.mower.g2408") is False


def test_a2_maintenance_point_code_keeps_its_model_specific_tier() -> None:
    assert (
        mower_device_code_tier(76, model="dreame.mower.g2408")
        is MowerDeviceCodeTier.ATTENTION
    )


@pytest.mark.parametrize("code", [74, 75, 76, 77, 78, 80])
def test_unverified_model_does_not_inherit_new_notice_meanings(code: int) -> None:
    assert mower_device_code_name(code, model="mova.mower.g2552") == (
        f"unknown_mower_device_code_{code}"
    )
    snapshot = _snapshot(code, "unknown", state="ERROR", model="mova.mower.g2552")
    assert snapshot.error_code == code
    assert snapshot.status_notice_code is None


def test_viax_500_low_light_return_is_a_status_notice() -> None:
    assert (
        mower_device_code_name(78, model="g2583")
        == "outside_operating_hours_low_light_returning"
    )
    snapshot = _snapshot(
        78,
        "unknown",
        realtime_error_code=78,
        state="RETURNING",
        model="mova.mower.g2583",
        account_type="mova",
    )

    assert snapshot.error_code is None
    assert snapshot.status_notice_code == 78
    assert snapshot.status_notice_name == "outside_operating_hours_low_light_returning"
    assert snapshot.status_notice_tier == "info"


@pytest.mark.parametrize(
    "model",
    [None, "dreame.mower.p2255", "dreame.mower.x1234", "mova.mower.x1234"],
)
def test_base_no_device_code_is_not_a_status_notice(model: str | None) -> None:
    assert (
        device_code_semantics.mower_status_notice_code(0, model=model)
        is None
    )


@pytest.mark.parametrize(
    ("code", "tier"),
    [
        (2, MowerDeviceCodeTier.ERROR),
        (27, MowerDeviceCodeTier.ATTENTION),
        (31, MowerDeviceCodeTier.ALERT),
        (56, MowerDeviceCodeTier.INFO),
    ],
)
def test_a2_app_tiers_are_preserved(
    code: int,
    tier: MowerDeviceCodeTier,
) -> None:
    assert mower_device_code_tier(code, model="dreame.mower.g2408") is tier


@pytest.mark.parametrize(
    ("code", "expected_name"),
    [
        (28, "blades_worn"),
        (29, "station_brush_worn"),
        (30, "maintenance_due"),
    ],
)
def test_attention_notices_do_not_override_mowing_for_model_variants(
    code: int,
    expected_name: str,
) -> None:
    snapshot = _snapshot(
        code,
        "fan_speed_error",
        realtime_error_code=code,
        state="MOWING",
        model="dreame.mower.x1234",
    )

    assert snapshot.state == "mowing"
    assert snapshot.activity == "mowing"
    assert snapshot.error_code is None
    assert snapshot.error_display is None
    assert snapshot.status_notice_code == code
    assert snapshot.status_notice_name == expected_name
    assert snapshot.status_notice_tier == "attention"


def test_mova_1000_station_brush_notice_matches_reported_device_code() -> None:
    snapshot = _snapshot(
        29,
        "unknown",
        realtime_error_code=29,
        state="MOWING",
        model="mova.mower.g2405c",
        account_type="mova",
    )

    assert snapshot.state == "mowing"
    assert snapshot.activity == "mowing"
    assert snapshot.error_code is None
    assert snapshot.error_display is None
    assert snapshot.status_notice_code == 29
    assert snapshot.status_notice_name == "station_brush_worn"
    assert snapshot.status_notice_tier == "attention"


def test_mova_1000_edge_mowing_start_uses_shared_lifecycle_code() -> None:
    snapshot = _snapshot(
        50,
        "unknown",
        realtime_error_code=50,
        state="MOWING",
        model="mova.mower.g2405c",
        account_type="mova",
    )

    assert snapshot.state == "mowing"
    assert snapshot.activity == "mowing"
    assert snapshot.error_code is None
    assert snapshot.status_notice_code == 50
    assert snapshot.status_notice_name == "mowing_task_started"
    assert snapshot.status_notice_tier == "info"


def test_a2_catalog_has_a_meaning_for_every_observed_app_code() -> None:
    for code in range(78):
        assert (
            device_code_semantics.mower_device_code_definition(
                code,
                model="dreame.mower.g2408",
            )
            is not None
        )


@pytest.mark.parametrize(
    ("code", "has_error", "has_warning", "name"),
    [
        (2, True, False, "mower_stuck"),
        (31, False, True, "return_to_station_failed"),
        (56, False, False, "bad_weather_protection_active"),
    ],
)
def test_inherited_device_status_uses_mower_registry(
    code: int,
    has_error: bool,
    has_warning: bool,
    name: str,
) -> None:
    device = SimpleNamespace(
        info=SimpleNamespace(model="dreame.mower.g2408"),
        capability=SimpleNamespace(new_state=True),
    )
    device.get_property = lambda prop: (
        code if getattr(prop, "name", None) == "ERROR" else 3
    )
    status = DreameMowerDeviceStatus(device)

    assert status.device_code == code
    assert status.error == code
    assert status.has_error is has_error
    assert status.has_warning is has_warning
    assert status.error_name == name
    assert status.error_image is None


@pytest.mark.parametrize(
    ("raw_state", "expected_state", "expected_name"),
    [
        (
            15,
            DreameMowerState.CHARGING_PAUSED_HIGH_TEMPERATURE,
            "charging_paused_high_temperature",
        ),
        (
            16,
            DreameMowerState.CHARGING_PAUSED_LOW_TEMPERATURE,
            "charging_paused_low_temperature",
        ),
        (19, DreameMowerState.REPOSITIONING, "repositioning"),
    ],
)
def test_viax_500_uses_model_specific_state_catalog(
    raw_state: int,
    expected_state: DreameMowerState,
    expected_name: str,
) -> None:
    device = SimpleNamespace(
        info=SimpleNamespace(model="mova.mower.g2583"),
        capability=SimpleNamespace(new_state=False),
    )
    device.get_property = lambda prop: (
        raw_state if getattr(prop, "name", None) == "STATE" else None
    )
    status = DreameMowerDeviceStatus(device)

    assert status.state is expected_state
    assert status.state_name == expected_name


@pytest.mark.parametrize(
    ("raw_state", "expected_state"),
    [
        (15, DreameMowerState.CLEAN_SUMMON),
        (16, DreameMowerState.STATION_RESET),
    ],
)
def test_viax_500_state_overrides_do_not_change_other_models(
    raw_state: int,
    expected_state: DreameMowerState,
) -> None:
    device = SimpleNamespace(
        info=SimpleNamespace(model="dreame.mower.g2408"),
        capability=SimpleNamespace(new_state=True),
    )
    device.get_property = lambda prop: (
        raw_state if getattr(prop, "name", None) == "STATE" else None
    )
    status = DreameMowerDeviceStatus(device)

    assert status.state is expected_state


@pytest.mark.parametrize(
    ("code", "inherited_name"),
    [(48, "lds_error"), (63, "blocked")],
)
def test_mower_info_event_does_not_override_healthy_docked_state(
    code: int,
    inherited_name: str,
) -> None:
    snapshot = _snapshot(
        code,
        inherited_name,
        realtime_error_code=code,
        state="CHARGING_COMPLETED",
    )

    assert snapshot.state == "charging_completed"
    assert snapshot.activity == "docked"
    assert snapshot.docked is True
    assert snapshot.raw_error_code == code
    assert snapshot.realtime_error_code == code
    assert snapshot.error_code is None
    assert snapshot.error_name is None
    assert snapshot.error_display is None
    assert snapshot.error_source is None


@pytest.mark.parametrize("code", [48, 50, 61, 63, 70])
def test_mower_lifecycle_event_codes_are_not_active_errors(code: int) -> None:
    snapshot = _snapshot(code, "route")

    assert snapshot.activity == "paused"
    assert snapshot.raw_error_code == code
    assert snapshot.error_source is None
    assert snapshot.error_display is None


@pytest.mark.parametrize("code", [48, 50, 61, 63, 70])
def test_mower_lifecycle_event_suppresses_stale_realtime_error(code: int) -> None:
    snapshot = _snapshot(code, "route", realtime_error_code=23)

    assert snapshot.activity == "paused"
    assert snapshot.raw_error_code == code
    assert snapshot.realtime_error_code == 23
    assert snapshot.error_code is None
    assert snapshot.error_source is None
    assert snapshot.error_display is None
