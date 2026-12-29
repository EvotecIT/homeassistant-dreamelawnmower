"""Contract tests for downloaded issue-report context."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from custom_components.dreame_lawn_mower.performance import (
    DreameLawnMowerPerformanceTracker,
)
from custom_components.dreame_lawn_mower.reporting import (
    build_coordinator_diagnostics,
    build_entity_diagnostics,
    build_maintenance_point_diagnostics,
    build_report_context,
)


def test_report_context_keeps_reproduction_facts_and_drops_local_user() -> None:
    context = build_report_context(
        system_info={
            "installation_type": "Home Assistant OS",
            "version": "2026.7.1",
            "python_version": "3.13.5",
            "arch": "x86_64",
            "os_name": "Linux",
            "user": "private-user",
            "timezone": "Europe/Warsaw",
        },
        integration_version="0.3.0",
        config_entry=SimpleNamespace(
            state=SimpleNamespace(value="loaded"),
            disabled_by=None,
            version=2,
            minor_version=1,
        ),
    )

    assert context["integration_version"] == "0.3.0"
    assert context["home_assistant"] == {
        "installation_type": "Home Assistant OS",
        "version": "2026.7.1",
        "python_version": "3.13.5",
        "arch": "x86_64",
        "os_name": "Linux",
    }
    assert context["config_entry"] == {
        "state": "loaded",
        "disabled_by": None,
        "version": 2,
        "minor_version": 1,
    }


def test_entity_diagnostics_capture_runtime_failure_without_identifiers() -> None:
    entries = [
        SimpleNamespace(
            entity_id="camera.garden_live_video",
            original_name="Live Video",
            translation_key=None,
            entity_category=None,
            disabled_by=None,
        )
    ]
    state = SimpleNamespace(
        state="idle",
        attributes={
            "last_stream_error": "accessToken=secret failed",
            "last_stream_error_code": "video_cloud_start_failed",
            "managed_xp2p_runtime_supported": True,
            "entity_picture": "/api/camera_proxy/camera.garden?token=secret",
        },
    )

    entities = build_entity_diagnostics(entries, lambda _entity_id: state)

    assert entities == [
        {
            "domain": "camera",
            "original_name": "Live Video",
            "translation_key": None,
            "entity_category": None,
            "disabled_by": None,
            "loaded": True,
            "available": True,
            "state": "idle",
            "attributes": {
                "last_stream_error": "accessToken=**REDACTED** failed",
                "last_stream_error_code": "video_cloud_start_failed",
                "managed_xp2p_runtime_supported": True,
                "entity_picture": "**REDACTED**",
            },
        }
    ]
    assert "garden_live_video" not in repr(entities)


def test_coordinator_diagnostics_sanitize_last_failure() -> None:
    diagnostics = build_coordinator_diagnostics(
        SimpleNamespace(
            last_update_success=False,
            last_exception=RuntimeError("refresh failed token=secret"),
            update_interval=timedelta(seconds=30),
        )
    )

    assert diagnostics == {
        "has_snapshot": False,
        "last_drive_check": None,
        "mqtt": None,
        "last_update_success": False,
        "compatibility": {"schedule_protocol": "unknown"},
        "last_scheduled_run": None,
        "last_exception_type": "RuntimeError",
        "last_exception": "refresh failed token=**REDACTED**",
        "update_interval_seconds": 30.0,
        "performance": None,
        "maintenance_points": {
            "source": "coordinator_cache",
            "current_map_index": None,
            "selected_point_id": None,
            "control_ready": False,
            "button_ready": False,
            "button_block_reason": (
                "No maintenance point is configured on the selected mower map."
            ),
            "control_point_source": None,
            "app_points_without_vector_ids": False,
            "app_maps": [],
            "vector_maps": [],
        },
        "mowing_preferences": None,
        "work_log_totals": None,
        "video_runtime": None,
        "last_maintenance_point_probe": None,
        "feature_capabilities": {
            "live_video": {"state": "unknown", "source": "unknown"},
            "point_cloud": {"state": "unknown", "source": "unknown"},
        },
    }


def test_coordinator_diagnostics_report_preference_shape_without_values() -> None:
    payload_shape = {
        "chunk_indices": [0, 1],
        "chunk_count": 2,
        "declared_size": 512,
        "received_size": 512,
        "payload_type": "array",
        "map_entry_count": 2,
        "alignment": "app_map_slots",
        "map_entries": [
            {
                "payload_index": 0,
                "resolved_map_index": 0,
                "entry_type": "object",
                "entry_keys": ["mode", "settings"],
                "settings_type": "object",
                "settings_entry_count": 0,
                "settings_value_types": [],
                "preference_field_keys": [],
            },
            {
                "payload_index": 1,
                "resolved_map_index": 1,
                "entry_type": "object",
                "entry_keys": ["mode", "settings"],
                "settings_type": "object",
                "settings_entry_count": 1,
                "settings_value_types": ["object"],
                "preference_field_keys": ["id", "mowingHeight", "version"],
            },
        ],
    }
    diagnostics = build_coordinator_diagnostics(
        SimpleNamespace(
            batch_device_data={
                "captured_at": "2026-09-01T09:33:05+00:00",
                "source": "mowing_preference_write_readback",
                "batch_mowing_preferences": {
                    "source": "batch_device_data_mowing_preferences",
                    "available": True,
                    "property_hint": "2.52",
                    "payload_shape": payload_shape,
                    "maps": [
                        {
                            "idx": 0,
                            "available": False,
                            "mode": 0,
                            "mode_name": "global",
                            "area_count": 0,
                            "preferences": [],
                        },
                        {
                            "idx": 1,
                            "available": True,
                            "mode": 0,
                            "mode_name": "global",
                            "area_count": 1,
                            "preferences": [
                                {
                                    "area_id": 0,
                                    "mowing_height_cm": 5.0,
                                    "edge_mowing_auto": True,
                                    "raw_setting": {"token": "secret"},
                                }
                            ],
                        },
                    ],
                    "errors": [],
                },
            },
            _pending_preference_confirmations=[
                SimpleNamespace(
                    confirmed_at=datetime(2026, 9, 1, 9, 33, 5, tzinfo=UTC),
                    map_index=1,
                    area_id=0,
                    field="mowing_height_cm",
                    version_values={"version": 164, "reported_version": 164},
                )
            ],
        )
    )

    preferences = diagnostics["mowing_preferences"]
    assert preferences["map_count"] == 2
    assert [entry["idx"] for entry in preferences["maps"]] == [0, 1]
    assert preferences["maps"][1]["preference_count"] == 1
    assert preferences["payload_shape"] == payload_shape
    assert preferences["cache_source"] == "mowing_preference_write_readback"
    assert preferences["pending_confirmation_count"] == 1
    assert preferences["pending_confirmations"] == [
        {
            "confirmed_at": "2026-09-01T09:33:05+00:00",
            "map_index": 1,
            "area_id": 0,
            "field": "mowing_height_cm",
            "versions": {"version": 164, "reported_version": 164},
        }
    ]
    assert "5.0" not in repr(preferences)
    assert "secret" not in repr(preferences)


def test_coordinator_diagnostics_collect_video_runtime_privately() -> None:
    diagnostics = build_coordinator_diagnostics(
        SimpleNamespace(
            last_update_success=True,
            last_exception=None,
            update_interval=timedelta(seconds=30),
            video_diagnostics_provider=lambda: {
                "video_delivery": {"relay_packet_count": 42},
                "last_runtime_input_diagnostics": {
                    "access_token": "secret",
                    "operation": "camera_stream_inputs",
                },
            },
        )
    )

    assert diagnostics["video_runtime"] == {
        "video_delivery": {"relay_packet_count": 42},
        "last_runtime_input_diagnostics": {
            "access_token": "**REDACTED**",
            "operation": "camera_stream_inputs",
        },
    }


def test_coordinator_diagnostics_include_privacy_safe_performance_history() -> None:
    values = iter((0.0, 0.5))
    performance = DreameLawnMowerPerformanceTracker(
        clock=lambda: next(values),
    )
    performance.start("foreground_refresh").finish()

    diagnostics = build_coordinator_diagnostics(
        SimpleNamespace(
            last_update_success=True,
            last_exception=None,
            update_interval=timedelta(seconds=30),
            performance=performance,
        )
    )

    assert diagnostics["performance"]["summary"]["foreground_refresh"] == {
        "count": 1,
        "latest_ms": 500.0,
        "average_ms": 500.0,
        "maximum_ms": 500.0,
        "outcomes": {"completed": 1},
    }
    assert diagnostics["performance"]["samples"][0]["phases_ms"] == {}


def test_coordinator_diagnostics_keep_current_and_captured_probe_evidence() -> None:
    captured = {
        "source": "map_probe",
        "captured_at": "2026-07-26T14:30:00+00:00",
        "current_map_index": 1,
        "selected_point_id": None,
        "control_ready": False,
        "app_points_without_vector_ids": True,
        "app_maps": [],
        "vector_maps": [],
    }

    diagnostics = build_coordinator_diagnostics(
        SimpleNamespace(
            last_update_success=True,
            last_exception=None,
            update_interval=timedelta(seconds=30),
            last_map_probe_result=captured,
        )
    )

    assert diagnostics["maintenance_points"]["source"] == "coordinator_cache"
    assert diagnostics["last_maintenance_point_probe"] == captured
    assert diagnostics["last_maintenance_point_probe"] is not captured


def test_maintenance_point_diagnostics_explain_app_vector_mismatch_privately() -> None:
    diagnostics = build_maintenance_point_diagnostics(
        SimpleNamespace(
            selected_map_index=0,
            selected_maintenance_point_id=None,
            data=SimpleNamespace(
                activity="paused",
                available=True,
                battery_level=94,
                docked=False,
                mowing=False,
                mowing_session_active=False,
                raw_attributes={},
                returning=False,
                state="paused",
                task_status="idle",
            ),
            app_maps={
                "current_map_index": 0,
                "maps": [
                    {
                        "idx": 0,
                        "current": True,
                        "available": True,
                        "payload_keys": ["map", "point"],
                        "summary": {
                            "point_count": 1,
                            "maintenance_point_ids": [301],
                            "point_type_codes": [
                                1,
                                "BackGarden",
                                True,
                            ],
                            "point_record_validation": {
                                "total_count": 1,
                                "exact_shape_count": 1,
                                "parser_accepted_count": 1,
                                "identified_count": 1,
                                "rejection_reason_counts": [
                                    {
                                        "reason": "type_not_integer",
                                        "count": 1,
                                    },
                                    {
                                        "reason": "BackGarden",
                                        "count": 1,
                                    },
                                ],
                                "value_type_shapes": [
                                    {
                                        "count": 1,
                                        "id_type": "number",
                                        "param_type": "number",
                                        "point_type": "array",
                                        "time_type": "number",
                                        "type_type": "number",
                                        "point_length": 2,
                                        "point_item_types": [
                                            "number",
                                            "BackGarden",
                                        ],
                                        "raw_id": 301,
                                    }
                                ],
                            },
                            "point_entry_shapes": [
                                {
                                    "kind": "object",
                                    "count": 1,
                                    "keys": [
                                        "id",
                                        "param",
                                        "point",
                                        "time",
                                        "type",
                                    ],
                                }
                            ],
                        },
                        "payload": {
                            "point": [
                                {
                                    "id": 301,
                                    "param": 0,
                                    "point": [5910, 12400],
                                    "time": 0,
                                    "type": 1,
                                }
                            ]
                        },
                    }
                ],
            },
            vector_map_details={
                "maps": [
                    {
                        "map_index": 0,
                        "clean_point_count": 0,
                        "clean_point_ids": [],
                    }
                ]
            },
        )
    )

    assert diagnostics == {
        "source": "coordinator_cache",
        "current_map_index": 0,
        "selected_point_id": None,
        "control_ready": True,
        "button_ready": True,
        "button_block_reason": None,
        "control_point_source": "app_map",
        "app_points_without_vector_ids": True,
        "app_maps": [
            {
                "map_index": 0,
                "current": True,
                "available": True,
                "point_payload_present": True,
                "point_count": 1,
                "maintenance_point_ids": [301],
                "point_type_codes": [1],
                "point_record_validation": {
                    "total_count": 1,
                    "exact_shape_count": 1,
                    "parser_accepted_count": 1,
                    "identified_count": 1,
                    "rejection_reason_counts": [
                        {
                            "reason": "type_not_integer",
                            "count": 1,
                        }
                    ],
                    "value_type_shapes": [
                        {
                            "count": 1,
                            "id_type": "number",
                            "param_type": "number",
                            "point_type": "array",
                            "time_type": "number",
                            "type_type": "number",
                            "point_length": 2,
                            "point_item_types": ["number"],
                        }
                    ],
                },
                "point_entry_shapes": [
                    {
                        "kind": "object",
                        "count": 1,
                        "keys": ["id", "param", "point", "time", "type"],
                    }
                ],
            }
        ],
        "vector_maps": [
            {
                "map_index": 0,
                "point_count": 0,
                "point_ids": [],
            }
        ],
    }
    assert "5910" not in repr(diagnostics)
    assert "12400" not in repr(diagnostics)
    assert "BackGarden" not in repr(diagnostics)


def test_map_probe_uses_probed_current_map_over_stale_coordinator_selection() -> None:
    diagnostics = build_maintenance_point_diagnostics(
        SimpleNamespace(
            selected_map_index=0,
            selected_maintenance_point_id=None,
            app_maps=None,
            vector_map_details=None,
        ),
        map_probe_payload={
            "app_maps": {
                "current_map_index": 1,
                "maps": [
                    {
                        "idx": 0,
                        "current": False,
                        "available": True,
                        "payload_keys": ["point"],
                        "summary": {"point_count": 0},
                    },
                    {
                        "idx": 1,
                        "current": True,
                        "available": True,
                        "payload_keys": ["point"],
                        "summary": {
                            "point_count": 1,
                            "point_entry_shapes": [
                                {
                                    "kind": "array",
                                    "count": 1,
                                    "length": 2,
                                    "item_types": ["number"],
                                }
                            ],
                        },
                    },
                ],
            },
            "batch_vector_map": {
                "details": {
                    "maps": [
                        {
                            "map_index": 0,
                            "clean_point_count": 1,
                            "clean_point_ids": [301],
                        },
                        {
                            "map_index": 1,
                            "clean_point_count": 0,
                            "clean_point_ids": [],
                        },
                    ]
                }
            },
        },
        captured_at="2026-07-26T14:30:00+00:00",
    )

    assert diagnostics["source"] == "map_probe"
    assert diagnostics["captured_at"] == "2026-07-26T14:30:00+00:00"
    assert diagnostics["current_map_index"] == 1
    assert diagnostics["control_ready"] is False
    assert diagnostics["app_points_without_vector_ids"] is True


def test_entity_diagnostics_redact_runtime_map_coordinates() -> None:
    entries = [
        SimpleNamespace(
            entity_id="sensor.garden_runtime_position_x",
            original_name="Runtime Position X",
            translation_key=None,
            entity_category=SimpleNamespace(value="diagnostic"),
            disabled_by=SimpleNamespace(value="integration"),
        ),
        SimpleNamespace(
            entity_id="camera.garden_map",
            original_name="Map",
            translation_key=None,
            entity_category=None,
            disabled_by=None,
        ),
    ]
    states = {
        "sensor.garden_runtime_position_x": SimpleNamespace(
            state="5910",
            attributes={
                "source": "cloud",
                "pose_x": 5910,
                "pose_y": 12400,
                "heading_deg": 63.5,
                "track_point_count": 17,
            },
        ),
        "camera.garden_map": SimpleNamespace(
            state="idle",
            attributes={
                "runtime_pose_x": 5910,
                "runtime_pose_y": 12400,
                "position_x": 5910,
                "position_y": 12400,
                "runtime_heading_deg": 63.5,
            },
        ),
    }

    entities = build_entity_diagnostics(entries, states.get)

    map_entity = next(item for item in entities if item["domain"] == "camera")
    position_entity = next(item for item in entities if item["domain"] == "sensor")
    assert position_entity["state"] == "**REDACTED**"
    assert position_entity["attributes"] == {
        "source": "cloud",
        "pose_x": "**REDACTED**",
        "pose_y": "**REDACTED**",
        "heading_deg": 63.5,
        "track_point_count": 17,
    }
    assert map_entity["attributes"] == {
        "runtime_pose_x": "**REDACTED**",
        "runtime_pose_y": "**REDACTED**",
        "position_x": "**REDACTED**",
        "position_y": "**REDACTED**",
        "runtime_heading_deg": 63.5,
    }


def test_entity_diagnostics_redact_identifier_sensor_state() -> None:
    entry = SimpleNamespace(
        entity_id="sensor.garden_mower_serial",
        unique_id="device-1_serial_number",
        original_name="Serial Number",
        translation_key=None,
        entity_category=SimpleNamespace(value="diagnostic"),
        disabled_by=None,
    )
    state = SimpleNamespace(state="SERIAL-123", attributes={"icon": "mdi:barcode"})

    entities = build_entity_diagnostics([entry], lambda _entity_id: state)

    assert entities[0]["state"] == "**REDACTED**"
    assert "SERIAL-123" not in repr(entities)
