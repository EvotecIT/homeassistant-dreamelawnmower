"""App tables explain cached codes without deciding mower safety."""

from types import SimpleNamespace

import pytest

from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
    device_code_catalog,
    device_code_semantics,
    mower_device_code_context,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
    device_code_observations as observations,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.models import (
    MODEL_NAME_MAP,
)

app_code_evidence = device_code_catalog.app_code_evidence
fault_catalog = device_code_catalog.fault_catalog
mower_device_code_definition = device_code_semantics.mower_device_code_definition
mower_fault_code = device_code_semantics.mower_fault_code
device_code_observations = observations.device_code_observations


@pytest.mark.parametrize(("family", "catalog", "missing", "legacy", "heartbeat"), [
    ("p2255", "p2255", {74, 78, 79}, 15, 41),
    ("g2422", "g2422", {74, 78, 79}, 15, 41),
    ("g2540d", "g2422", {74, 78, 79}, 15, 41),
    ("g2408", "g2408", {78, 79}, 8, 47),
    ("g2568e", "g2568", {78, 79}, 8, 47),
    ("g2541g", "g2541", {78, 79}, 6, 49),
    ("q2501c", "q2501", {78, 79}, 5, 50),
    ("g2566a", "g2566", {79}, 18, 39),
])
def test_family_coverage_by_build(family, catalog, missing, legacy, heartbeat):
    model = f"dreame.mower.{family}"
    assert fault_catalog(model) == catalog
    for build in (911, 920, 926, 977, 978, 983):
        rows = {}
        for code in range(81):
            matches = [
                row for row in app_code_evidence(code, model) if build in row["builds"]
            ]
            if code in missing or (code == 80 and build < 977):
                assert matches == []
                continue
            row, = matches
            rows[code] = row
        assert sum("legacy" in r["tables"] for r in rows.values()) == (
            legacy + int(build < 983)
        )
        assert sum("heartbeat" in r["tables"] for r in rows.values()) == (
            heartbeat - int(build < 983) - int(build < 977)
        )
        assert rows[25]["symbol"] == (
            "FAULT_ROBOT_BOOT_ABNORMAL" if build == 983 else "FAULT_MAP_FILE_CRACK"
        )
        assert mower_fault_code(25, model=model) == 25


@pytest.mark.parametrize(("family", "code", "symbol"), [
    ("p2255", 44, "ALERT_AUTOBUILD_BORDER"),
    ("g2540a", 19, "FAULT_LOCATION_LOST"),
    ("g2540d", 0, "FAULT_HANGING"),
    ("g2422", 73, "FAULT_TOP_COVER_OPEN"),
    ("g2408", 44, "ALERT_AUTOBUILD_STOP"),
    ("g2568d", 45, "ALERT_AUTOBUILD_SIDE"),
    ("g2541e", 46, "FAULT_RIGHT_CUTTER"),
    ("g2541e", 47, "INFO_NEW_MAP"),
    ("q2501a", 39, "FAULT_EDGE_BLADE_LOSS"),
    ("q2501a", 45, "FAULT_RIGHT_FRONT_WHEEL"),
    ("q2501a", 47, "FAULT_EDGE_CUTTER"),
    ("g2566a", 74, "INFO_CRUISE_TASK_FINISH"),
    ("g2566a", 78, "INFO_LIGHT_LOW_BACK_CHARGING"),
])
def test_family_specific_identifiers(family, code, symbol):
    result = mower_device_code_context(code, model=f"dreame.mower.{family}")
    assert result["app_evidence"][0]["symbol"] == symbol
    assert result["automatic_recovery"] is False


@pytest.mark.parametrize("model", sorted(set(MODEL_NAME_MAP) | {
    "mova.mower.g2584c", "mova.mower.g2538a", "mova.mower.g2566a",
    "mova.mower.g2408", "dreame.mower.g3255", "unknown.mower.g2541",
}))
def test_every_model_keeps_its_operational_definition(model):
    for code in [*range(81), 4321]:
        context = mower_device_code_context(code, model=model)
        definition = mower_device_code_definition(code, model=model)
        assert context["tier"] == (definition.tier.value if definition else "unknown")
        assert context["name"] == (
            definition.name if definition else f"unknown_mower_device_code_{code}"
        )
        if not model.startswith("dreame.") or model.endswith("g3255"):
            assert context["app_catalog"] is None
            if model == "mova.mower.g2529c" and 74 <= code <= 77:
                row, = context["app_evidence"]
                assert row["builds"] == row["tables"] == []
                assert row["symbol"] == {
                    74: "FAULT_CRUISE_TASK_FINISH",
                    75: "FAULT_GO_TO_CLEANPOINT_SUCCESS",
                    76: "FAULT_GO_TO_CLEANPOINT_FAILED",
                    77: "FAULT_EXCEPTION_ON_WAY_TO_CLEANPOINT",
                }[code]
            else:
                assert context["app_evidence"] == []
        if model.startswith("mova."):
            exact = (
                model.split(".")[-1] in {"g2529c", "g2529f", "g2584a"}
                and code in {0, 55, 74, 75, 76, 77}
            ) or (model == "mova.mower.g2583" and code == 78)
            assert context["catalog_source"] == (
                "exact_mova_override" if exact else "shared_registry"
            )


def report(model, frame, **values):
    snapshot = SimpleNamespace(descriptor=SimpleNamespace(model=model), **values)
    device = SimpleNamespace(realtime_properties={"1.1": {"value": frame}})
    return device_code_observations(snapshot, device)


@pytest.mark.parametrize("length,model", [
    (20, "dreame.mower.g2540d"), (21, "mova.mower.g2529d"),
])
def test_each_heartbeat_bit_preserves_its_index_including_unassigned(length, model):
    for code in range(80):
        frame = [206, *([0] * (length - 2)), 206]
        frame[1 + code // 8] = 1 << (code % 8)
        evidence = report(model, frame)
        assert evidence["heartbeat_bits"] == [code]
        item, = evidence["observations"]
        assert item["channels"] == ["heartbeat_1.1"]
        assert item["code"] == code
        if code == 79:
            assert item["registry_tier"] == "unknown"
        if code == 0 and length == 21:
            assert item["registry_name"] is None
            assert item["registry_tier"] == "unknown"


@pytest.mark.parametrize("bad", [
    None, [], [206, 1, 206], [206, *([0] * 19)], [206, True, *([0] * 17), 206],
    [206, *([0] * 18), 1, 206], "invalid",
])
def test_invalid_frames_do_not_erase_conflicting_property_evidence(bad):
    evidence = report(
        "mova.mower.g2529c", bad, raw_error_code=0, realtime_error_code=55,
        _suppressed_error_code=0,
    )
    assert evidence["heartbeat_bits"] is None
    lifted, battery = evidence["observations"]
    assert lifted["channels"] == ["raw_2.2", "suppressed"]
    assert lifted["registry_name"] == "robot_lifted"
    assert battery["registry_name"] == "cannot_start_low_battery"


def test_empty_frame_is_distinct_from_missing_and_unknown_model():
    frame = [206, *([0] * 18), 206]
    assert report("dreame.mower.g2408", frame)["heartbeat_bits"] == []
    assert report("mova.mower.g2408", frame)["heartbeat_bits"] is None
    assert report("dreame.mower.g3255", frame)["heartbeat_bits"] is None
    assert report("dreame.mower.g2408", None, raw_error_code=-1)["observations"] == []


@pytest.mark.parametrize("result", [None, 0, False, 1, -4004, "0"])
def test_extended_a3_mqtt_frame_accepts_only_success_or_implicit_result(result):
    frame = [206, 2, *([0] * 9), 100, 65, 255, 0, 0, 128, 202, 186, 1, 128, 206]
    device = SimpleNamespace(realtime_properties={
        "1.1": {"siid": 1, "piid": 1, "code": result, "value": frame},
    })
    snapshot = SimpleNamespace(descriptor=SimpleNamespace(model="dreame.mower.g2541e"))
    evidence = device_code_observations(snapshot, device)
    if result is None or type(result) is int and result == 0:
        assert evidence["heartbeat_bits"] == [1, 80, 95]
        _, cooling, unknown = evidence["observations"]
        assert cooling["registry_name"] == "lidar_cooling"
        assert unknown["registry_tier"] == "unknown"
    else:
        assert evidence["heartbeat_bits"] is None
    assert report("dreame.mower.g2408", frame)["heartbeat_bits"] is None


@pytest.mark.parametrize(("code", "meaning"), [
    (0, "robot_lifted"), (16, "scheduled_mowing_suspended_low_light"),
    (59, "battery_temperature_too_low"), (80, "lidar_cooling"),
])
def test_shared_registry_conflicts_stay_visible(code, meaning):
    context = mower_device_code_context(code, model="dreame.mower.g2566a")
    assert context["meaning_ambiguous"]
    assert context["possible_meanings"] == [context["name"], meaning]
    assert context["recovery_checks"]
