"""Unit tests for mower model normalization."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.types import (
    DreameMowerState,
)
from dreame_lawn_mower_client.models import (
    descriptor_from_cloud_record,
    display_name_for_model,
    firmware_update_support_from_device,
    remote_control_state_safe,
    snapshot_from_device,
)

from .fixture_data import load_json_fixture


class _FakeInfo:
    def __init__(self) -> None:
        self.firmware_version = "4.3.6_0320"
        self.hardware_version = "Linux"
        self.raw = {
            "online": True,
            "sn": "G2408051LEE0090632",
            "ver": "4.3.6_0320",
            "updateTime": "2025-04-22 10:03:44",
            "latestStatus": 13,
            "featureCode": -1,
            "featureCode2": -1,
            "status": "Live",
            "deviceInfo": {
                "pluginForceUpdate": True,
                "firmwareDevelopType": "SINGLE_PLATFORM",
                "releaseAt": "1741340511687",
                "updatedAt": "1762737943926",
                "status": "Live",
            },
        }


class _FakeStatus:
    def __init__(self) -> None:
        self.state = SimpleNamespace(name="PAUSED")
        self.state_name = "paused"
        self.task_status = None
        self.task_status_name = "unknown"
        self.error = None
        self.error_name = "no_error"
        self.has_error = False
        self.battery_level = 79
        self.paused = False
        self.returning = False
        self.docked = False
        self.running = False
        self.scheduled_clean = False
        self.shortcut_task = False
        self.cleaning_mode = None
        self.cleaning_mode_name = "unknown"
        self.attributes = {
            "started": True,
            "charging": False,
            "mapping_available": True,
            "capabilities": ["lidar_navigation", "map"],
        }


class _FakeDevice:
    def __init__(self) -> None:
        self.available = True
        self.device_connected = True
        self.cloud_connected = True
        self.status = _FakeStatus()
        self.info = _FakeInfo()
        self.capability = SimpleNamespace(list=["lidar_navigation", "map"])
        self.unknown_properties = {}
        self.realtime_properties = {}
        self.last_realtime_message = None

    def get_property(self, _prop):
        return None


def test_snapshot_tracks_mowing_preference_announcement_timestamp() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "customName": "Garden mower",
            "model": "dreame.mower.g2408",
        },
        account_type="dreame",
        country="eu",
    )
    assert descriptor is not None
    device = _FakeDevice()
    device.realtime_properties["2.52"] = {
        "value": {},
        "last_seen": 456.0,
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.mowing_preferences_event_at == 456.0


class _FakeErrorStatus(_FakeStatus):
    def __init__(self) -> None:
        super().__init__()
        self.error = SimpleNamespace(value=31)
        self.error_name = "left_wheell_speed"
        self.has_error = True
        self.attributes = {
            **self.attributes,
            "error": "Left wheell speed",
        }


class _FakeErrorDevice(_FakeDevice):
    def __init__(self) -> None:
        super().__init__()
        self.status = _FakeErrorStatus()


def test_descriptor_maps_known_model_names() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
            "bindDomain": "example.invalid",
            "mac": "AA:BB:CC:DD:EE:FF",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None
    assert descriptor.display_model == "A2"
    assert descriptor.title == "Garage Mower (A2)"


def test_descriptor_maps_a2_3000_model_name() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-127",
            "model": "dreame.mower.g2568d",
            "customName": "Garden Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None
    assert descriptor.display_model == "A2 3000"
    assert descriptor.title == "Garden Mower (A2 3000)"


def test_descriptor_uses_cloud_display_name_for_unknown_rebadge_model() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-2",
            "model": "mova.mower.x1234",
            "customName": "Front Mower",
            "deviceInfo": {"displayName": "Lidax Ultra 800"},
        },
        account_type="mova",
        country="eu",
    )

    assert descriptor is not None
    assert descriptor.display_model == "LiDAX Ultra 800"
    assert descriptor.title == "Front Mower (LiDAX Ultra 800)"


def test_descriptor_accepts_generic_mower_prefix() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-3",
            "model": "lidax.mower.z1000",
            "deviceInfo": {"displayName": "Viax 300"},
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None
    assert descriptor.model == "lidax.mower.z1000"
    assert descriptor.display_model == "Viax 300"


def test_viax_300_raw_model_maps_to_hardware_family_without_display_name() -> None:
    assert display_name_for_model("mova.mower.g2420b") == "VIAX 300"
    assert display_name_for_model("mova.mower.g2420a") == "VIAX 250"


def test_descriptor_rejects_non_mower_models() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-4",
            "model": "dreame.vacuum.r2216",
            "deviceInfo": {"displayName": "Vacuum"},
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is None


def test_display_name_for_model_prefers_known_mapping_over_fallback_name() -> None:
    assert (
        display_name_for_model(
            "dreame.mower.g2408",
            fallback_name="Lidax Ultra 800",
        )
        == "A2"
    )


@pytest.mark.parametrize(
    ("family", "expected_name"),
    [
        ("p2255", "A1"),
        ("g2422", "A1 Pro"),
        ("g2540", "A1 Pro"),
        ("g2408", "A2"),
        ("g2568", "A2"),
        ("q2501", "A3"),
        ("g2541", "A3 Pro"),
    ],
)
@pytest.mark.parametrize("suffix", ["", "z", "r2"])
def test_app_family_names_cover_base_and_suffix_without_inventing_skus(
    family: str, expected_name: str, suffix: str
) -> None:
    assert display_name_for_model(f"dreame.mower.{family}{suffix}") == expected_name


def test_family_name_preserves_cloud_product_name_and_exact_retail_identity() -> None:
    assert (
        display_name_for_model("dreame.mower.q2501c", fallback_name="A3 AWD 2000")
        == "A3 AWD 2000"
    )
    assert display_name_for_model("dreame.mower.q2501a") == "A3 AWD 1000"
    assert display_name_for_model("dreame.mower.g2568d") == "A2 3000"
    assert display_name_for_model("dreame.mower.g2540d") == "A1 Pro 2000"


@pytest.mark.parametrize(
    "model",
    [
        "mova.mower.g2568a",
        "other.mower.q2501a",
        "dreame.vacuum.g2408",
        "dreame.mower.g2408-invalid",
        "dreame.mower.g2408.extra",
        "dreame.mower.g9999a",
    ],
)
def test_family_name_does_not_guess_across_brands_or_invalid_identifiers(
    model: str,
) -> None:
    assert display_name_for_model(model) == model


@pytest.mark.parametrize(
    ("model", "expected_name"),
    [
        ("dreame.mower.g2540d", "A1 Pro 2000"),
        ("mova.mower.g2405a", "MOVA 600"),
        ("mova.mower.g2405b", "MOVA 600 Kit"),
        ("mova.mower.g2405c", "MOVA 1000"),
        ("mova.mower.g2529b", "LiDAX Ultra 800"),
        ("mova.mower.g2529d", "LiDAX Ultra 1200"),
        ("mova.mower.g2552", "VIAX 250"),
        ("mova.mower.g2583", "VIAX 500"),
    ],
)
def test_display_name_for_submitted_model_identifiers(
    model: str,
    expected_name: str,
) -> None:
    assert display_name_for_model(model) == expected_name


@pytest.mark.parametrize(
    ("state", "expected_state", "expected_activity"),
    [
        (
            DreameMowerState.CHARGING_PAUSED_HIGH_TEMPERATURE,
            "charging_paused_high_temperature",
            "docked",
        ),
        (
            DreameMowerState.CHARGING_PAUSED_LOW_TEMPERATURE,
            "charging_paused_low_temperature",
            "docked",
        ),
        (DreameMowerState.REPOSITIONING, "repositioning", "idle"),
    ],
)
def test_viax_500_normalized_state_reaches_snapshot_without_cross_model_alias(
    state: DreameMowerState,
    expected_state: str,
    expected_activity: str,
) -> None:
    descriptor = descriptor_from_cloud_record(
        {"did": "viax-500", "model": "mova.mower.g2583"},
        account_type="mova",
        country="eu",
    )
    assert descriptor is not None
    device = _FakeDevice()
    device.status.state = state
    device.status.state_name = expected_state
    device.status.attributes["started"] = False

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.state == expected_state
    assert snapshot.activity == expected_activity
    assert snapshot.docked is (expected_activity == "docked")
    assert snapshot.mowing is False


def test_descriptor_maps_lidax_ultra_1000_model_name() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-5",
            "model": "mova.mower.g2529c",
            "customName": "Mowercedes",
            "deviceInfo": {"displayName": "Lidax Ultra 1000"},
        },
        account_type="mova",
        country="eu",
    )

    assert descriptor is not None
    assert descriptor.display_model == "LiDAX Ultra 1000"
    assert descriptor.title == "Mowercedes (LiDAX Ultra 1000)"


def test_descriptor_maps_lidax_ultra_2000_model_name() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-6",
            "model": "mova.mower.g2529f",
            "customName": "Back Lawn",
            "deviceInfo": {"displayName": "Lidax Ultra 2000"},
        },
        account_type="mova",
        country="us",
    )

    assert descriptor is not None
    assert descriptor.display_model == "LiDAX Ultra 2000"
    assert descriptor.title == "Back Lawn (LiDAX Ultra 2000)"


def test_descriptor_maps_lidax_ultra_2000_awd_model_name() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-6-awd",
            "model": "mova.mower.g2584a",
            "customName": "Side Lawn",
            "deviceInfo": {"displayName": "Lidax Ultra 2000 AWD"},
        },
        account_type="mova",
        country="us",
    )

    assert descriptor is not None
    assert descriptor.display_model == "LiDAX Ultra 2000 AWD"
    assert descriptor.title == "Side Lawn (LiDAX Ultra 2000 AWD)"


def test_descriptor_maps_a3_awd_pro_3500_model_name() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-6",
            "model": "dreame.mower.g2541e",
            "customName": "Back Garden",
            "deviceInfo": {"displayName": "A3 AWD Pro 3500"},
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None
    assert descriptor.display_model == "A3 AWD Pro 3500"
    assert descriptor.title == "Back Garden (A3 AWD Pro 3500)"


def test_descriptor_maps_a3_awd_1000_model_name() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-7",
            "model": "dreame.mower.q2501a",
            "customName": "Front Garden",
            "deviceInfo": {"displayName": "A3 AWD 1000"},
        },
        account_type="dreame",
        country="ru",
    )

    assert descriptor is not None
    assert descriptor.display_model == "A3 AWD 1000"
    assert descriptor.title == "Front Garden (A3 AWD 1000)"


def test_snapshot_uses_state_name_before_boolean_helpers() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    snapshot = snapshot_from_device(descriptor, _FakeDevice())

    assert snapshot.activity == "paused"
    assert snapshot.state == "paused"
    assert snapshot.started is True
    assert snapshot.charging is False
    assert snapshot.raw_charging is False
    assert snapshot.mapping_available is True
    assert snapshot.online is True
    assert snapshot.device_connected is True
    assert snapshot.cloud_connected is True
    assert snapshot.serial_number == "G2408051LEE0090632"
    assert snapshot.cloud_update_time == "2025-04-22 10:03:44"
    assert snapshot.unknown_property_count == 0
    assert snapshot.realtime_property_count == 0
    assert snapshot.last_realtime_method is None
    assert snapshot.capabilities == ("lidar_navigation", "map")


def test_snapshot_reclassifies_inherited_code_31_as_mower_alert() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    snapshot = snapshot_from_device(descriptor, _FakeErrorDevice())

    assert snapshot.activity == "paused"
    assert snapshot.state == "paused"
    assert snapshot.error_code is None
    assert snapshot.error_name is None
    assert snapshot.error_text is None
    assert snapshot.error_display is None
    assert snapshot.status_notice_code == 31
    assert snapshot.status_notice_name == "return_to_station_failed"
    assert snapshot.status_notice_tier == "alert"


def test_snapshot_uses_mower_alert_when_vacuum_text_says_no_error() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.error = SimpleNamespace(value=31)
    device.status.error_name = "no_error"
    device.status.has_error = True
    device.status.attributes = {
        **device.status.attributes,
        "error": "No error",
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "paused"
    assert snapshot.error_code is None
    assert snapshot.error_name is None
    assert snapshot.error_text is None
    assert snapshot.error_display is None
    assert snapshot.status_notice_code == 31
    assert snapshot.status_notice_display == "Return to station failed"


def test_snapshot_falls_back_to_error_code_when_label_is_unknown() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.error = SimpleNamespace(value=73)
    device.status.error_name = "no_error"
    device.status.has_error = True
    device.status.attributes = {
        **device.status.attributes,
        "error": "No error",
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "error"
    assert snapshot.error_name == "top_cover_open"
    assert snapshot.error_text is None
    assert snapshot.error_display == "Top cover open"


def test_snapshot_keeps_realtime_error_diagnostic_when_status_says_no_error() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="CHARGING")
    device.status.state_name = "charging"
    device.status.error = SimpleNamespace(value=-1)
    device.status.error_name = "no_error"
    device.status.has_error = False
    device.status.docked = True
    device.status.returning = True
    device.status.attributes = {
        **device.status.attributes,
        "charging": True,
        "error": "No error",
        "mower_state": "charging",
        "returning": True,
        "status": "Returning",
    }
    device.realtime_properties = {
        "2.2": {
            "siid": 2,
            "piid": 2,
            "property_name": "ERROR",
            "value": 54,
        }
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "docked"
    assert snapshot.error_code == -1
    assert snapshot.raw_error_code == -1
    assert snapshot.realtime_error_code == 54
    assert snapshot.error_source is None
    assert snapshot.error_name == "no_error"
    assert snapshot.error_text == "No error"
    assert snapshot.error_display == "No error"
    assert snapshot.status_notice_code is None
    assert snapshot.status_notice_display is None
    assert snapshot.docked is True
    assert snapshot.raw_docked is True
    assert snapshot.charging is True
    assert snapshot.raw_charging is True
    assert snapshot.returning is False
    assert snapshot.raw_returning is True
    assert snapshot.realtime_property_count == 1


def test_snapshot_treats_charging_state_as_effectively_docked() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="CHARGING_COMPLETED")
    device.status.state_name = "charging_completed"
    device.status.docked = False
    device.status.attributes = {
        **device.status.attributes,
        "charging": False,
        "mower_state": "charging_completed",
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "docked"
    assert snapshot.docked is True
    assert snapshot.raw_docked is False
    assert snapshot.charging is False
    assert snapshot.raw_charging is False
    assert snapshot.started is False
    assert snapshot.raw_started is True


def test_snapshot_treats_charging_state_as_effectively_charging() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="CHARGING")
    device.status.state_name = "charging"
    device.status.charging = False
    device.status.attributes = {
        **device.status.attributes,
        "charging": False,
        "mower_state": "charging",
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "docked"
    assert snapshot.charging is True
    assert snapshot.raw_charging is False
    assert snapshot.docked is True


def test_snapshot_treats_docked_sticky_returning_as_raw_only() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="CHARGING")
    device.status.state_name = "charging"
    device.status.returning = True
    device.status.attributes = {
        **device.status.attributes,
        "charging": True,
        "mower_state": "charging",
        "returning": True,
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "docked"
    assert snapshot.docked is True
    assert snapshot.charging is True
    assert snapshot.raw_charging is True
    assert snapshot.started is False
    assert snapshot.raw_started is True
    assert snapshot.returning is False
    assert snapshot.raw_returning is True


@pytest.mark.parametrize(
    ("raw_docked", "raw_charging"),
    [
        (True, False),
        (False, True),
        (True, True),
    ],
)
def test_snapshot_prefers_station_flags_over_stale_returning_state(
    raw_docked: bool,
    raw_charging: bool,
) -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.q2501a",
            "customName": "Garden Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="RETURNING")
    device.status.state_name = "returning"
    device.status.docked = raw_docked
    device.status.returning = True
    device.status.running = True
    device.status.attributes = {
        **device.status.attributes,
        "charging": raw_charging,
        "mower_state": "returning",
        "returning": True,
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.state == "returning"
    assert snapshot.activity == "docked"
    assert snapshot.docked is True
    assert snapshot.raw_docked is raw_docked
    assert snapshot.charging is raw_charging
    assert snapshot.raw_charging is raw_charging
    assert snapshot.started is False
    assert snapshot.returning is False
    assert snapshot.raw_returning is True
    assert snapshot.mowing is False


def test_snapshot_treats_returning_running_flag_as_returning_not_mowing() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="RETURNING")
    device.status.state_name = "returning"
    device.status.returning = True
    device.status.running = True
    device.status.docked = False
    device.status.attributes = {
        **device.status.attributes,
        "charging": False,
        "mower_state": "returning",
        "returning": True,
        "running": True,
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "returning"
    assert snapshot.returning is True
    assert snapshot.raw_returning is True
    assert snapshot.mowing is False
    assert snapshot.started is True
    assert snapshot.docked is False


def test_snapshot_treats_returning_state_as_returning_without_raw_flag() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="RETURNING")
    device.status.state_name = "returning"
    device.status.returning = False
    device.status.running = False
    device.status.docked = False
    device.status.attributes = {
        **device.status.attributes,
        "charging": False,
        "mower_state": "returning",
        "returning": False,
        "running": False,
        "started": True,
    }
    device.status.current_map = SimpleNamespace(active_segments=[1, 2, 3])

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "returning"
    assert snapshot.returning is True
    assert snapshot.raw_returning is False
    assert snapshot.mowing is False
    assert snapshot.started is True
    assert snapshot.docked is False


def test_snapshot_treats_mowing_state_as_mowing_without_running_flag() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="MOWING")
    device.status.state_name = "mowing"
    device.status.running = False
    device.status.docked = False
    device.status.attributes = {
        **device.status.attributes,
        "charging": False,
        "mower_state": "mowing",
        "running": False,
        "started": True,
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "mowing"
    assert snapshot.mowing is True
    assert snapshot.raw_started is True
    assert snapshot.started is True
    assert snapshot.docked is False


def test_snapshot_exposes_live_session_metrics_and_current_zone() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="MOWING")
    device.status.state_name = "mowing"
    device.status.running = True
    device.status.attributes = {
        **device.status.attributes,
        "charging": False,
        "mower_state": "mowing",
        "running": True,
        "started": True,
        "cleaned_area": 42,
        "cleaning_time": 58,
        "current_segment": 7,
    }
    device.status.current_zone = SimpleNamespace(segment_id=7, name="Front Lawn")
    device.status.current_map = SimpleNamespace(
        cleaned_area=42,
        cleaning_time=58,
        active_segments=[7, 9],
        robot_segment=7,
        empty_map=False,
    )

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "mowing"
    assert snapshot.cleaned_area == 42
    assert snapshot.cleaning_time == 58
    assert snapshot.active_segment_count == 2
    assert snapshot.current_zone_id == 7
    assert snapshot.current_zone_name == "Front Lawn"


def test_snapshot_counts_active_task_regions_from_mova_task_payload() -> None:
    """MOVA publishes active zone ids in realtime property 2.50."""
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "mova.mower.g2584a",
            "customName": "MOVA mower",
        },
        account_type="mova",
        country="us",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="MOWING")
    device.status.state_name = "mowing"
    device.status.running = True
    device.status.attributes = {
        **device.status.attributes,
        "charging": False,
        "mower_state": "mowing",
        "running": True,
        "started": True,
    }
    # The inherited status layer can synthesize every map segment when it
    # cannot classify the MOVA task. The verified task payload must win.
    device.status.current_map = SimpleNamespace(active_segments=[1, 2, 3, 4])
    device.realtime_properties["2.1"] = {
        "value": 1,
        "last_seen": 124.0,
        "changed_at": 122.0,
    }
    device.realtime_properties["2.50"] = {
        "value": (
            '{"d":{"area_id":[],"estimate_time":4841,"exe":true,"o":102,'
            '"region_id":[1,3],"status":true,"time":21257},"t":"TASK"}'
        ),
        "last_seen": 122.0,
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "mowing"
    assert snapshot.active_segment_count == 2
    assert snapshot.task_operation == 102
    assert snapshot.task_region_ids == (1, 3)
    assert snapshot.task_area_ids is None


def test_snapshot_preserves_active_spot_area_ids_from_task_payload() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "mova.mower.g2584a",
            "customName": "MOVA mower",
        },
        account_type="mova",
        country="us",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="MOWING")
    device.status.state_name = "mowing"
    device.status.running = True
    device.status.attributes = {
        **device.status.attributes,
        "charging": False,
        "mower_state": "mowing",
        "running": True,
        "started": True,
    }
    device.realtime_properties["2.1"] = {
        "value": 1,
        "last_seen": 124.0,
        "changed_at": 122.0,
    }
    device.realtime_properties["2.50"] = {
        "value": (
            '{"d":{"area_id":[4,6],"exe":true,"o":103,'
            '"region_id":[],"status":true},"t":"TASK"}'
        ),
        "last_seen": 123.0,
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "mowing"
    assert snapshot.task_operation == 103
    assert snapshot.task_region_ids is None
    assert snapshot.task_area_ids == (4, 6)


def test_snapshot_rejects_task_regions_older_than_active_state() -> None:
    """A previous session's retained task must not override the current map."""
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "mova.mower.g2584a",
            "customName": "MOVA mower",
        },
        account_type="mova",
        country="us",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="MOWING")
    device.status.state_name = "mowing"
    device.status.running = True
    device.status.attributes = {
        **device.status.attributes,
        "charging": False,
        "mower_state": "mowing",
        "running": True,
        "started": True,
    }
    device.status.current_map = SimpleNamespace(active_segments=[1, 2, 3, 4])
    device.realtime_properties["2.1"] = {
        "value": 1,
        "last_seen": 124.0,
        "changed_at": 124.0,
    }
    device.realtime_properties["2.50"] = {
        "value": (
            '{"d":{"exe":true,"o":102,"region_id":[1],"status":true},'
            '"t":"TASK"}'
        ),
        "last_seen": 123.0,
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "mowing"
    assert snapshot.active_segment_count == 4
    assert snapshot.task_operation is None
    assert snapshot.task_region_ids is None
    assert snapshot.task_area_ids is None


def test_snapshot_preserves_task_regions_across_active_state_transitions() -> None:
    """Pause/resume transitions must not invalidate the current task frame."""
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "mova.mower.g2584a",
            "customName": "MOVA mower",
        },
        account_type="mova",
        country="us",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="PAUSED")
    device.status.state_name = "paused"
    device.status.paused = True
    device.status.attributes = {
        **device.status.attributes,
        "charging": False,
        "mower_state": "paused",
        "running": False,
        "started": True,
    }
    device.status.current_map = SimpleNamespace(active_segments=[1, 2, 3, 4])
    device.realtime_properties["2.1"] = {
        "value": 3,
        "last_seen": 124.0,
        "changed_at": 124.0,
        "active_session_started_at": 122.0,
    }
    device.realtime_properties["2.50"] = {
        "value": (
            '{"d":{"exe":true,"o":102,"region_id":[1,3],"status":true},'
            '"t":"TASK"}'
        ),
        "last_seen": 123.0,
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "paused"
    assert snapshot.active_segment_count == 2
    assert snapshot.task_operation == 102
    assert snapshot.task_region_ids == (1, 3)


def test_snapshot_falls_back_when_active_task_has_no_regions() -> None:
    """Whole-lawn task payloads leave map segments as the active source."""
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "mova.mower.g2584a",
            "customName": "MOVA mower",
        },
        account_type="mova",
        country="us",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="MOWING")
    device.status.state_name = "mowing"
    device.status.running = True
    device.status.attributes = {
        **device.status.attributes,
        "charging": False,
        "mower_state": "mowing",
        "running": True,
        "started": True,
    }
    device.status.current_map = SimpleNamespace(active_segments=[1, 2, 3])
    device.realtime_properties["2.50"] = {
        "value": (
            '{"d":{"exe":true,"o":102,"region_id":[],"status":true},'
            '"t":"TASK"}'
        ),
        "last_seen": 123.0,
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "mowing"
    assert snapshot.active_segment_count == 3
    assert snapshot.task_operation == 102
    assert snapshot.task_region_ids is None


def test_snapshot_rejects_retained_task_regions_while_docked() -> None:
    """A retained 2.50 task frame must not look active after docking."""
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="CHARGING_COMPLETED")
    device.status.state_name = "charging_completed"
    device.status.docked = True
    device.status.attributes = {
        **device.status.attributes,
        "charging": False,
        "started": False,
    }
    device.status.current_map = SimpleNamespace(active_segments=[1, 2, 3])
    device.realtime_properties["2.50"] = {
        "value": (
            '{"d":{"exe":true,"o":3,"region_id":[1],"status":true},'
            '"t":"TASK"}'
        ),
        "last_seen": 123.0,
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "docked"
    assert snapshot.active_segment_count is None
    assert snapshot.task_operation is None
    assert snapshot.task_region_ids is None
    assert snapshot.task_area_ids is None


def test_field_trip_returning_fixture_matches_normalized_state() -> None:
    payload, snapshot = _field_trip_fixture_snapshot(
        "field_trip_returning_summary.json"
    )
    expected = payload["capture"]["expected"]

    assert snapshot.activity == expected["activity"]
    assert snapshot.mowing is expected["mowing"]
    assert snapshot.returning is expected["returning"]
    assert snapshot.docked is expected["docked"]
    assert snapshot.started is expected["started"]


def test_field_trip_charging_completed_fixture_matches_normalized_state() -> None:
    payload, snapshot = _field_trip_fixture_snapshot(
        "field_trip_charging_completed_summary.json"
    )
    _assert_field_trip_snapshot_matches_expected(payload, snapshot)


def test_field_trip_charging_fixture_matches_normalized_state() -> None:
    payload, snapshot = _field_trip_fixture_snapshot("field_trip_charging_summary.json")
    _assert_field_trip_snapshot_matches_expected(payload, snapshot)


def _field_trip_fixture_snapshot(fixture_name: str):
    payload = load_json_fixture(fixture_name)
    raw_status = payload["capture"]["raw_status"]
    descriptor = descriptor_from_cloud_record(
        {
            "did": "field-trip-device",
            "model": payload["model"],
            "customName": "Field Trip Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name=raw_status["state"])
    device.status.state_name = raw_status["state_name"]
    device.status.battery_level = raw_status["battery_level"]
    device.status.charging = raw_status["charging"]
    device.status.docked = raw_status["docked"]
    device.status.running = raw_status["running"]
    device.status.returning = raw_status["returning"]
    device.status.started = raw_status["started"]
    device.status.attributes = raw_status["attributes"]

    snapshot = snapshot_from_device(descriptor, device)

    return payload, snapshot


def _assert_field_trip_snapshot_matches_expected(payload, snapshot) -> None:
    expected = payload["capture"]["expected"]

    assert snapshot.activity == expected["activity"]
    assert snapshot.mowing is expected["mowing"]
    assert snapshot.returning is expected["returning"]
    assert snapshot.docked is expected["docked"]
    assert snapshot.raw_docked is expected["raw_docked"]
    assert snapshot.charging is expected["charging"]
    assert snapshot.raw_charging is expected["raw_charging"]
    assert snapshot.started is expected["started"]
    assert snapshot.raw_started is expected["raw_started"]
    assert remote_control_state_safe(snapshot) is expected["manual_drive_safe"]


def test_snapshot_ignores_sticky_has_error_when_error_details_say_no_error() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="CHARGING")
    device.status.state_name = "charging"
    device.status.error = SimpleNamespace(value=-1)
    device.status.error_name = "no_error"
    device.status.has_error = True
    device.status.attributes = {
        **device.status.attributes,
        "charging": True,
        "error": "No error",
        "mower_state": "charging",
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "docked"
    assert snapshot.error_code == -1
    assert snapshot.error_name == "no_error"
    assert snapshot.error_text == "No error"


def test_snapshot_keeps_bare_has_error_when_no_error_details_exist() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.status.error = None
    device.status.error_name = None
    device.status.has_error = True
    device.status.attributes = {
        key: value for key, value in device.status.attributes.items() if key != "error"
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.activity == "error"
    assert snapshot.error_code is None
    assert snapshot.error_name is None
    assert snapshot.error_text is None


def test_snapshot_tracks_realtime_and_unknown_diagnostics() -> None:
    descriptor = descriptor_from_cloud_record(
        {
            "did": "device-1",
            "model": "dreame.mower.g2408",
            "customName": "Garage Mower",
        },
        account_type="dreame",
        country="eu",
    )

    assert descriptor is not None

    device = _FakeDevice()
    device.unknown_properties = {
        -113852866: {"did": -113852866, "value": 123},
    }
    device.realtime_properties = {
        "3.1": {"siid": 3, "piid": 1, "value": 80},
        "9.4": {"siid": 9, "piid": 4, "value": {"blob": 123}},
    }
    device.last_realtime_message = {
        "received_at": 123456.0,
        "message": {"method": "properties_changed", "params": []},
    }

    snapshot = snapshot_from_device(descriptor, device)

    assert snapshot.unknown_property_count == 1
    assert snapshot.realtime_property_count == 2
    assert snapshot.last_realtime_method == "properties_changed"


def test_firmware_update_support_preserves_evidence_without_guessing_ota() -> None:
    device = _FakeDevice()

    support = firmware_update_support_from_device(
        device,
        cloud_device_info={
            "ver": "4.3.6_0320",
            "deviceInfo": {"pluginForceUpdate": False},
        },
        cloud_device_list_page={
            "page": {
                "records": [
                    {
                        "latestStatus": 13,
                        "deviceInfo": {"firmwareDevelopType": "SINGLE_PLATFORM"},
                    }
                ]
            }
        },
    )

    assert support.current_version == "4.3.6_0320"
    assert support.hardware_version == "Linux"
    assert support.cloud_update_time == "2025-04-22 10:03:44"
    assert support.plugin_force_update is True
    assert support.plugin_force_update_sources == {
        "cached_device_info": True,
        "cloud_device_info": False,
    }
    assert support.plugin_status == "Live"
    assert support.firmware_develop_type == "SINGLE_PLATFORM"
    assert support.latest_status == 13
    assert support.update_available is None
    assert support.candidate_update_fields["info.ver"] == "4.3.6_0320"
    assert support.candidate_update_fields["info.updateTime"] == ("2025-04-22 10:03:44")
    assert support.candidate_update_fields["deviceInfo.pluginForceUpdate"] is True
    assert (
        support.candidate_update_fields[
            "cloud_device_info.deviceInfo.pluginForceUpdate"
        ]
        is False
    )
    assert (
        support.candidate_update_fields[
            "cloud_device_list_page.page.records[0].latestStatus"
        ]
        == 13
    )
    assert (
        support.candidate_update_fields[
            "cloud_device_list_page.page.records[0].deviceInfo.firmwareDevelopType"
        ]
        == "SINGLE_PLATFORM"
    )
    assert support.warnings == ("plugin_force_update_conflict",)
    assert "differs across cloud metadata sources" in support.reason
    assert support.evidence["info"]["latestStatus"] == 13
    assert support.evidence["cloud_device_info"]["deviceInfo"] == {
        "pluginForceUpdate": False
    }
    assert support.evidence["cloud_device_list_page"]["page"] == {"record_count": 1}
    assert support.evidence["cloud_device_list_page"]["records"][0] == {
        "latestStatus": 13,
        "deviceInfo": {"firmwareDevelopType": "SINGLE_PLATFORM"},
    }
    assert support.evidence["pluginForceUpdateSources"] == {
        "cached_device_info": True,
        "cloud_device_info": False,
    }


def test_firmware_update_support_tracks_live_like_plugin_sources() -> None:
    device = _FakeDevice()

    support = firmware_update_support_from_device(
        device,
        cloud_device_info={
            "ver": "4.3.6_0320",
            "latestStatus": 6,
            "deviceInfo": {"pluginForceUpdate": False},
        },
        cloud_device_list_page={
            "records": [
                {
                    "ver": "4.3.6_0320",
                    "latestStatus": 6,
                    "deviceInfo": {
                        "pluginForceUpdate": True,
                        "firmwareDevelopType": "SINGLE_PLATFORM",
                    },
                }
            ]
        },
    )

    assert support.plugin_force_update_sources == {
        "cached_device_info": True,
        "cloud_device_info": False,
        "cloud_device_list_page.records[0]": True,
    }
    assert support.warnings == ("plugin_force_update_conflict",)
    assert support.update_available is None
    assert (
        support.candidate_update_fields[
            "cloud_device_list_page.records[0].deviceInfo.pluginForceUpdate"
        ]
        is True
    )
    assert (
        support.candidate_update_fields[
            "cloud_device_list_page.records[0].deviceInfo.firmwareDevelopType"
        ]
        == "SINGLE_PLATFORM"
    )


def test_firmware_update_support_marks_update_state() -> None:
    device = _FakeDevice()
    device.status.state = SimpleNamespace(name="UPGRADING")

    support = firmware_update_support_from_device(device)

    assert support.update_state == "upgrading"
    assert support.update_available is None
    assert support.reason == "Mower reports an update-related state."


def test_firmware_update_support_marks_batch_ota_upgrading_state() -> None:
    device = _FakeDevice()

    support = firmware_update_support_from_device(
        device,
        batch_ota_info={
            "source": "batch_device_data_ota_info",
            "available": True,
            "update_available": None,
            "auto_upgrade_enabled": False,
            "ota_info": [2, 83],
            "ota_state": 2,
            "ota_state_name": "upgrading",
            "ota_progress": 83,
        },
    )

    assert support.update_state == "upgrading"
    assert support.update_available is None
    assert support.ota_state == 2
    assert support.ota_state_name == "upgrading"
    assert support.ota_progress == 83
    assert support.reason == "Mower reports an update-related state."


def test_firmware_update_support_uses_verified_batch_ota_signal() -> None:
    device = _FakeDevice()

    support = firmware_update_support_from_device(
        device,
        cloud_device_info={
            "ver": "4.3.6_0320",
            "deviceInfo": {"pluginForceUpdate": False},
        },
        batch_ota_info={
            "source": "batch_device_data_ota_info",
            "available": True,
            "update_available": True,
            "auto_upgrade_enabled": False,
            "ota_status": 0,
        },
    )

    assert support.update_available is True
    assert support.batch_ota_available is True
    assert support.auto_upgrade_enabled is False
    assert support.ota_status == 0
    assert support.reason == (
        "Batch OTA info reports that a mower firmware update is available."
    )
    assert support.candidate_update_fields["batch_ota_info.update_available"] is True
    assert (
        support.candidate_update_fields["batch_ota_info.auto_upgrade_enabled"] is False
    )
    assert support.candidate_update_fields["batch_ota_info.ota_status"] == 0
    assert support.evidence["batch_ota_info"] == {
        "source": "batch_device_data_ota_info",
        "available": True,
        "update_available": True,
        "auto_upgrade_enabled": False,
        "ota_status": 0,
    }
    assert support.plugin_force_update_sources == {
        "cached_device_info": True,
        "cloud_device_info": False,
    }
    assert support.warnings == ("plugin_force_update_conflict",)


def test_firmware_update_support_uses_cloud_firmware_check_target() -> None:
    device = _FakeDevice()

    support = firmware_update_support_from_device(
        device,
        cloud_firmware_check={
            "source": "cloud_check_device_version",
            "available": True,
            "update_available": True,
            "current_version": "4.3.6_0320",
            "latest_version": "4.3.6_0447",
            "firmware_type": "PLATFORM",
            "force_update": False,
            "status": 1,
            "changelog": None,
            "changelog_available": False,
            "changelog_error": {
                "code": 10005,
                "msg": "missing required request parameter: lang",
                "success": False,
            },
        },
        batch_ota_info={
            "source": "batch_device_data_ota_info",
            "available": True,
            "update_available": True,
            "auto_upgrade_enabled": False,
            "ota_status": 0,
        },
    )

    assert support.update_available is True
    assert support.cloud_check_available is True
    assert support.cloud_check_update_available is True
    assert support.latest_version == "4.3.6_0447"
    assert support.release_summary is None
    assert support.release_summary_available is False
    assert support.reason == (
        "Cloud checkDeviceVersion and batch OTA info both report that a mower "
        "firmware update is available."
    )
    assert support.candidate_update_fields["cloud_firmware_check.latest_version"] == (
        "4.3.6_0447"
    )
    assert support.evidence["cloud_firmware_check"]["firmware_type"] == "PLATFORM"
    assert support.evidence["cloud_firmware_check"]["changelog_available"] is False


def test_firmware_update_support_uses_batch_ota_no_update_signal() -> None:
    device = _FakeDevice()

    support = firmware_update_support_from_device(
        device,
        batch_ota_info={
            "source": "batch_device_data_ota_info",
            "available": True,
            "update_available": False,
            "auto_upgrade_enabled": True,
            "ota_status": 1,
        },
    )

    assert support.update_available is False
    assert support.batch_ota_available is True
    assert support.auto_upgrade_enabled is True
    assert support.ota_status == 1
    assert support.reason == (
        "Batch OTA info reports that no mower firmware update is available."
    )


def test_firmware_update_support_tracks_debug_catalog_candidates() -> None:
    device = _FakeDevice()

    support = firmware_update_support_from_device(
        device,
        batch_ota_info={
            "source": "batch_device_data_ota_info",
            "available": True,
            "update_available": True,
            "auto_upgrade_enabled": False,
            "ota_status": 0,
        },
        debug_ota_catalog={
            "source": "debug_ota_catalog",
            "available": True,
            "model_name": "g2408",
            "current_version": "4.3.6_0320",
            "current_version_present": False,
            "changelog_available": False,
            "latest_release_candidates": [
                {
                    "track": "BUILD",
                    "latest_release_version": "4.3.6_0562",
                },
                {
                    "track": "PREBUILD",
                    "latest_release_version": "4.3.6_0550",
                },
            ],
            "warnings": [
                "debug_catalog_unverified",
                "debug_catalog_not_device_approved",
                "debug_catalog_has_no_changelog",
            ],
        },
    )

    assert support.update_available is True
    assert support.debug_catalog_available is True
    assert support.debug_catalog_current_version_present is False
    assert support.debug_catalog_changelog_available is False
    assert support.debug_catalog_latest_release_candidates == (
        {
            "track": "BUILD",
            "latest_release_version": "4.3.6_0562",
        },
        {
            "track": "PREBUILD",
            "latest_release_version": "4.3.6_0550",
        },
    )
    assert (
        support.candidate_update_fields[
            "debug_ota_catalog.latest_release_candidates[0].latest_release_version"
        ]
        == "4.3.6_0562"
    )
    assert support.evidence["debug_ota_catalog"]["model_name"] == "g2408"
    assert support.evidence["debug_ota_catalog"]["current_version_present"] is False
    assert support.evidence["debug_ota_catalog"]["changelog_available"] is False


def test_firmware_update_support_summarizes_root_records() -> None:
    device = _FakeDevice()

    support = firmware_update_support_from_device(
        device,
        cloud_device_list_page={
            "current": 1,
            "size": 20,
            "total": 1,
            "records": [{"latestStatus": 13}],
        },
    )

    assert support.evidence["cloud_device_list_page"] == {
        "current": 1,
        "size": 20,
        "total": 1,
        "root": {"record_count": 1},
        "records": [{"latestStatus": 13}],
    }
    assert "cloud_device_list_page.total" not in support.candidate_update_fields
    assert (
        support.candidate_update_fields[
            "cloud_device_list_page.records[0].latestStatus"
        ]
        == 13
    )
