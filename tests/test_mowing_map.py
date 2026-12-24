"""Contracts for stable mowing backgrounds and truthful runtime overlays."""

import json
import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import RLock
from types import SimpleNamespace

import pytest
from PIL import Image

from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
    client_mowing_map,
    map_geometry,
    mowing_map_geometry,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.map_visuals import (
    map_render_style,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.models import (
    DreameLawnMowerStatusBlob,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.mowing_map import (
    MAX_SCENE_POINTS,
    MAX_TRAIL_POINTS,
    MAX_TRAIL_SEGMENTS,
    build_mowing_map_scene,
    mowing_map_overlay,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.mowing_map_geometry import (  # noqa: E501
    stripe_angle,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.vector_map import (
    DreameLawnMowerVectorBoundary,
    DreameLawnMowerVectorContour,
    DreameLawnMowerVectorMap,
    DreameLawnMowerVectorMowPath,
    DreameLawnMowerVectorZone,
)

NOW = datetime(2026, 9, 6, 12, tzinfo=UTC)


class _TrackingClient(
    SimpleNamespace, client_mowing_map._DreameLawnMowerClientMowingMapMixin,
):
    """Exercise the actual trail binding with isolated position evidence."""

    _runtime_live_geometry_identity = None

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._runtime_map_identity_expires_at = None
        self._runtime_geometry_lock = RLock()
        self._runtime_geometry_revision = 0
        self._runtime_geometry_map_index = None
        self._observed_map_geometry = None


def garden():
    return DreameLawnMowerVectorMap(
        map_index=2,
        map_id=7,
        name="Garden",
        boundary=DreameLawnMowerVectorBoundary(0, 0, 1000, 500),
        zones=(
            DreameLawnMowerVectorZone(
                zone_id=1,
                points=((0, 0), (1000, 0), (1000, 500), (0, 500)),
            ),
        ),
    )


def telemetry():
    return DreameLawnMowerStatusBlob(
        supported=True,
        frame_valid=True,
        received_at=NOW.isoformat(),
        candidate_runtime_pose_x=200,
        candidate_runtime_pose_y=200,
        candidate_runtime_heading_deg=0,
    )


def test_background_composites_with_the_host_without_claiming_cut_coverage():
    style = map_render_style("mint")
    scene = build_mowing_map_scene(garden(), style=style)
    with Image.open(BytesIO(scene.image_png)) as image:
        assert image.getpixel((0, 0))[3] == 0
        # An interior sample away from boundaries and the zone label.
        x, y = scene.projection.point(200, 100)
        assert 0 < image.getpixel((x, y))[3] <= 64
    # The existing camera palette remains unchanged.
    assert style.background[3] == 255
    assert style.zone_fills[0][3] == 230


@pytest.mark.parametrize("field", ["clean_points", "cruise_points"])
def test_every_rendered_point_collection_counts_against_the_budget(field):
    vector = replace(garden(), **{field: ((10, 10),) * MAX_SCENE_POINTS})
    with pytest.raises(ValueError, match="geometry budget"):
        build_mowing_map_scene(vector, style=map_render_style())


def test_input_budget_precedes_map_parsing_and_ignores_unneeded_history(monkeypatch):
    monkeypatch.setattr(client_mowing_map, "MAX_SCENE_INPUT_UNITS", 10)
    assert client_mowing_map.bounded_mowing_map_batch(
        {
            "MAP.0": "small",
            "MAP.info": 5,
            "M_PATH.0": "x" * 100,
        }
    ) == {"MAP.0": "small", "MAP.info": 5}
    with pytest.raises(ValueError, match="input budget"):
        client_mowing_map.bounded_mowing_map_batch({"MAP.0": "x" * 11})
    monkeypatch.setattr(client_mowing_map, "MAX_SCENE_CHUNKS", 1)
    with pytest.raises(ValueError, match="chunk budget"):
        client_mowing_map.bounded_mowing_map_batch({"MAP.0": "a", "MAP.1": "b"})


def test_sync_scene_bounds_the_geometry_probe_before_decoding(monkeypatch):
    monkeypatch.setattr(client_mowing_map, "MAX_SCENE_INPUT_UNITS", 10)
    monkeypatch.setattr(
        client_mowing_map, "_parse_drawable_batch_vector_map",
        lambda *args, **kwargs: pytest.fail("Oversized input reached the parser"),
    )
    client = _TrackingClient(
        _sync_get_vector_map_batch_data=lambda: {"MAP.0": "x" * 11},
    )
    with pytest.raises(ValueError, match="input budget"):
        client._sync_get_mowing_map_scene(
            map_index=0, style=map_render_style(), label_scale=1,
        )


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_background_dimensions_and_overlay_share_projection(rotation):
    scene = build_mowing_map_scene(garden(), style=map_render_style(rotation=rotation))
    with Image.open(BytesIO(scene.image_png)) as image:
        assert image.size == (scene.projection.width, scene.projection.height)
    overlay = mowing_map_overlay(scene, telemetry(), map_index=2, active=True, now=NOW)
    position = overlay["position"]
    assert (position["x"], position["y"]) == scene.projection.point(200, 200)
    assert position["heading"] == (270 + rotation) % 360
    assert overlay["coverage_available"] is False


def test_historical_paths_do_not_change_background_or_claim_mission_coverage():
    original = garden()
    style = map_render_style()
    first = build_mowing_map_scene(original, style=style)
    original.mow_paths = (DreameLawnMowerVectorMowPath(1, (((10, 10), (500, 200)),)),)
    second = build_mowing_map_scene(original, style=style)
    assert second.revision == first.revision
    assert second.image_png == first.image_png
    recreated = build_mowing_map_scene(replace(original, map_id=8), style=style)
    assert recreated.revision != first.revision


@pytest.mark.parametrize(
    "change,status",
    [
        ({"frame_valid": False}, "unavailable"),
        ({"received_at": (NOW - timedelta(seconds=91)).isoformat()}, "stale"),
        ({"received_at": (NOW + timedelta(seconds=6)).isoformat()}, "stale"),
        ({"received_at": "invalid"}, "unavailable"),
        ({"candidate_runtime_pose_x": 1001}, "out_of_bounds"),
        ({"candidate_runtime_pose_x": float("nan")}, "out_of_bounds"),
    ],
)
def test_unverified_position_is_not_shown(change, status):
    scene = build_mowing_map_scene(garden(), style=map_render_style())
    overlay = mowing_map_overlay(
        scene,
        replace(telemetry(), **change),
        map_index=2,
        active=True,
        now=NOW,
    )
    assert overlay["position"] is None
    assert overlay["position_status"] == status


def test_map_mismatch_hides_both_marker_and_trail():
    scene = build_mowing_map_scene(garden(), style=map_render_style())
    overlay = mowing_map_overlay(
        scene,
        telemetry(),
        map_index=1,
        active=True,
        now=NOW,
        track_segments=(((10, 10), (20, 20)),),
    )
    assert overlay["position"] is None
    assert overlay["trail"] == []
    assert overlay["position_status"] == "map_mismatch"


def test_trail_preserves_gaps_and_stays_bounded():
    scene = build_mowing_map_scene(garden(), style=map_render_style())
    overlay = mowing_map_overlay(
        scene,
        telemetry(),
        map_index=2,
        active=True,
        now=NOW,
        track_segments=(((10, 10), (20, 20), (10**309, 2000), (30, 30), (40, 40)),),
    )
    assert [len(part) for part in overlay["trail"]] == [2, 2]
    crowded = mowing_map_overlay(
        scene,
        telemetry(),
        map_index=2,
        active=True,
        now=NOW,
        track_segments=(tuple((n % 500, 100) for n in range(MAX_TRAIL_POINTS + 100)),),
    )
    assert sum(len(part) for part in crowded["trail"]) == MAX_TRAIL_POINTS
    many = mowing_map_overlay(
        scene,
        telemetry(),
        map_index=2,
        active=True,
        now=NOW,
        track_segments=tuple(((n % 400, 10), (n % 400, 20)) for n in range(300)),
    )
    # The card ignores the WHOLE trail above its segment budget: keep the newest.
    assert len(many["trail"]) == MAX_TRAIL_SEGMENTS
    assert many["trail"][-1] == [
        list(scene.projection.point(299 % 400, 10)),
        list(scene.projection.point(299 % 400, 20)),
    ]
    ended = mowing_map_overlay(
        scene,
        telemetry(),
        map_index=2,
        active=False,
        now=NOW,
        track_segments=(((10, 10), (20, 20)),),
    )
    assert ended["trail"] == []


def test_camera_and_interactive_overlay_share_dock_evidence_after_session_ends():
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        client_position,
        position_tracking,
    )

    now = datetime.now(UTC)
    tracker = position_tracking.MowerPositionTracker()
    tracker.record(replace(telemetry(), received_at=now.isoformat()), map_index=2)
    client = _TrackingClient(
        _position_tracker=tracker,
        _expire_runtime_live_tracking=lambda: False,
        _latest_snapshot=SimpleNamespace(
            available=True,
            activity="docked",
            state="charging",
            docked=True,
            state_event_at=(now - timedelta(seconds=2)).timestamp(),
        ),
        _latest_runtime_status_blob=None,
        _runtime_live_map_index=None,
        _runtime_session_active=False,
        _runtime_live_track_segments=(),
    )
    position = client_position.vector_map_position(client, garden())
    scene = build_mowing_map_scene(garden(), style=map_render_style())
    mixin = client_mowing_map._DreameLawnMowerClientMowingMapMixin
    overlay = mixin.mowing_map_runtime_overlay(client, scene)
    assert position.status == overlay["position_status"] == "known_dock"
    assert overlay["position_observed_at"] == position.details()["position_observed_at"]
    assert overlay["position"]["x"] == scene.projection.point(position.x, position.y)[0]
    assert overlay["trail"] == []
    assert overlay["docked"] is True


def test_interactive_client_does_not_bypass_replaced_geometry_rejection():
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        position_tracking,
    )

    now = datetime.now(UTC)
    blob = replace(telemetry(), received_at=now.isoformat())
    tracker = position_tracking.MowerPositionTracker()
    tracker.record(blob, map_index=2)
    client = _TrackingClient(
        _position_tracker=tracker,
        _expire_runtime_live_tracking=lambda: False,
        _latest_snapshot=SimpleNamespace(available=True, activity="mowing"),
        _latest_runtime_status_blob=blob,
        _runtime_live_task_id=None,
        _runtime_live_map_index=2,
        _runtime_session_active=True,
        _runtime_live_track_segments=(((10, 10), (20, 20)),),
    )
    mixin = client_mowing_map._DreameLawnMowerClientMowingMapMixin
    first = build_mowing_map_scene(garden(), style=map_render_style())
    assert mixin.mowing_map_runtime_overlay(client, first)["position"] is not None
    replaced = build_mowing_map_scene(
        replace(garden(), map_id=8), style=map_render_style()
    )
    overlay = mixin.mowing_map_runtime_overlay(client, replaced)
    assert overlay["position"] is None
    assert overlay["trail"] == []


def test_current_marker_expiry_remains_bound_to_measurement_time():
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        position_tracking,
    )

    observed = NOW - timedelta(seconds=89)
    position = position_tracking.MowerPosition(200, 200, 0, observed.timestamp(), 2)
    scene = build_mowing_map_scene(garden(), style=map_render_style())
    overlay = mowing_map_overlay(
        scene,
        replace(telemetry(), received_at=observed.isoformat()),
        map_index=2,
        active=True,
        retained_position=position,
        now=NOW,
    )
    assert overlay["position_status"] == "current"
    assert overlay["updated_at"] == overlay["position_observed_at"]


def _named_garden():
    return replace(garden(), zones=(
        DreameLawnMowerVectorZone(
            zone_id=1, name="Front",
            points=((0, 0), (600, 0), (600, 500), (0, 500)),
        ),
        DreameLawnMowerVectorZone(
            zone_id=2, name="Back",
            points=((600, 0), (1000, 0), (1000, 300), (800, 500), (600, 500)),
        ),
        # Unnamed zones draw no label and publish none.
        DreameLawnMowerVectorZone(
            zone_id=3, points=((0, 0), (10, 0), (10, 10)),
        ),
    ))


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_zone_labels_publish_the_renderers_label_point(rotation):
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.vector_map import (  # noqa: E501
        zone_label_points,
    )

    vector_map = _named_garden()
    scene = build_mowing_map_scene(
        vector_map, style=map_render_style(rotation=rotation)
    )
    drawn = {
        zone.zone_id: pixel
        for zone, pixel in zone_label_points(vector_map, scene.projection.point)
    }

    assert [(label.zone_id, label.name) for label in scene.zone_labels] == [
        (1, "Front"), (2, "Back"),
    ]
    for label in scene.zone_labels:
        assert label.as_dict() == {
            "zone_id": label.zone_id, "name": label.name,
            "label_x": label.label_x, "label_y": label.label_y,
        }
        # Projecting the native point lands on the drawn label (within a pixel).
        px, py = scene.projection.point_exact(label.label_x, label.label_y)
        assert abs(px - drawn[label.zone_id][0]) <= 1
        assert abs(py - drawn[label.zone_id][1]) <= 1


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_projection_native_point_inverts_the_pixel_projection(rotation):
    projection = build_mowing_map_scene(
        garden(), style=map_render_style(rotation=rotation)
    ).projection

    for point in ((0, 0), (1000, 500), (123, 456)):
        x, y = projection.native_point(*projection.point_exact(*point))
        assert x == pytest.approx(point[0]) and y == pytest.approx(point[1])


def test_unlabeled_background_is_the_same_canvas_without_zone_names():
    named = build_mowing_map_scene(_named_garden(), style=map_render_style())
    with Image.open(BytesIO(named.image_png)) as labeled, Image.open(
        BytesIO(named.image_png_unlabeled)
    ) as unlabeled:
        assert labeled.size == unlabeled.size
        assert labeled.tobytes() != unlabeled.tobytes()
    plain = build_mowing_map_scene(garden(), style=map_render_style())
    # Without names both variants are identical and no zone is listed.
    assert plain.image_png == plain.image_png_unlabeled
    assert plain.zone_labels == ()


def test_trail_stays_with_a_recent_last_known_marker_between_pose_packets():
    """A packet without a pose must not blank the session trail for viewers."""
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.position_tracking import (  # noqa: E501
        MowerPosition,
    )

    scene = build_mowing_map_scene(garden(), style=map_render_style())
    segments = (((10, 10), (20, 20), (30, 30)),)

    def last_known(age_seconds):
        return MowerPosition(
            x=20, y=20, heading=None, map_index=2,
            observed_at=(NOW - timedelta(seconds=age_seconds)).timestamp(),
            status="last_known",
        )

    recent = mowing_map_overlay(
        scene, None, map_index=2, active=True, now=NOW,
        track_segments=segments, retained_position=last_known(5),
    )
    assert recent["position_status"] == "last_known"
    assert [len(part) for part in recent["trail"]] == [3]
    stale = mowing_map_overlay(
        scene, None, map_index=2, active=True, now=NOW,
        track_segments=segments, retained_position=last_known(600),
    )
    assert stale["trail"] == []
    ended = mowing_map_overlay(
        scene, None, map_index=2, active=False, now=NOW,
        track_segments=segments, retained_position=last_known(5),
    )
    assert ended["trail"] == []


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_geometry_lands_on_the_background_canvas(rotation):
    vector = replace(
        _named_garden(),
        contours=(
            DreameLawnMowerVectorContour(
                contour_id=(1, 0), points=((0, 0), (600, 0), (600, 500)),
            ),
            DreameLawnMowerVectorContour(contour_id=(2, 0), points=((0, 0),)),
        ),
        charger=(600, 250),
    )
    scene = build_mowing_map_scene(vector, style=map_render_style(rotation=rotation))
    geometry = json.loads(scene.geometry_json)

    assert [zone["id"] for zone in geometry["zones"]] == [1, 2, 3]
    # An edge without a drawable outline cannot be selected on the map.
    assert [entry["id"] for entry in geometry["contours"]] == [[1, 0]]
    assert geometry["zones"][0]["points"][2] == pytest.approx(
        scene.projection.point_exact(600, 500), abs=0.06
    )
    assert geometry["dock"] == pytest.approx(
        scene.projection.point_exact(600, 250), abs=0.06
    )


def test_geometry_labels_reuse_zone_names_and_bound_other_searches(monkeypatch):
    searched = []

    def search(points):
        searched.append(len(points))
        return 5.0, 6.0

    monkeypatch.setattr(mowing_map_geometry, "polygon_label_point", search)
    detailed = tuple((x, (x % 2) * 500) for x in range(1000))
    unnamed = DreameLawnMowerVectorZone(9, detailed, "")
    vector = replace(
        _named_garden(),
        zones=(*_named_garden().zones, unnamed),
        spot_areas=(replace(unnamed, zone_id=1),),
    )
    scene = build_mowing_map_scene(vector, style=map_render_style())
    zones = {zone["id"]: zone for zone in json.loads(scene.geometry_json)["zones"]}

    unnamed_count = sum(not zone.name for zone in vector.zones)
    assert len(searched) == unnamed_count + 1
    assert max(searched) <= mowing_map_geometry.MAX_LABEL_POINTS
    for label in scene.zone_labels:
        assert zones[label.zone_id]["label"] == pytest.approx(
            scene.projection.point_exact(label.label_x, label.label_y), abs=1.5
        )


def test_a_label_stays_out_of_a_notch_that_thinning_removes():
    notch = (
        (0, 0), (500, 0), (1000, 0), (1000, 500), (1000, 1000), (875, 1000),
        (750, 1000), (500, 100), (250, 1000), (125, 1000), (0, 1000),
        *((0, 18 * k) for k in range(54, 0, -1)),
    )
    # Off the pixel grid, a rounded corner would already lie outside the outline.
    spot = DreameLawnMowerVectorZone(1, tuple((x + 2, y + 2) for x, y in notch))
    scene = build_mowing_map_scene(
        replace(
            garden(),
            boundary=DreameLawnMowerVectorBoundary(-100, 0, 1100, 1200),
            spot_areas=(spot,),
        ),
        style=map_render_style(),
    )
    published = json.loads(scene.geometry_json)["spots"][0]
    outline = published["points"]
    assert published["label"] in outline or (
        map_geometry._signed_boundary_distance(published["label"], outline) > 0
    )


def test_a_named_label_rounded_out_of_a_thin_zone_moves_back_inside():
    outline = [(10.2, 5.0), (10.4, 5.0), (10.4, 90.0), (10.2, 90.0)]
    zone = DreameLawnMowerVectorZone(1, tuple((k, k) for k in range(4)), "Strip")
    projection = SimpleNamespace(point_exact=lambda x, _y: outline[x])
    label = json.loads(
        mowing_map_geometry.mowing_map_geometry_json(
            replace(garden(), zones=(zone,), charger=None), projection, {1: (10, 48)}
        )
    )["zones"][0]["label"]
    assert label != [10, 48]
    assert label in [list(point) for point in outline] or (
        map_geometry._signed_boundary_distance(label, outline) > 0
    )


def test_an_edge_change_alone_publishes_a_new_revision():
    contour = DreameLawnMowerVectorContour(
        contour_id=(1, 0), points=((0, 0), (600, 0), (600, 500)),
    )
    before = build_mowing_map_scene(_named_garden(), style=map_render_style())
    after = build_mowing_map_scene(
        replace(_named_garden(), contours=(contour,)), style=map_render_style()
    )
    assert before.image_png == after.image_png
    assert before.revision != after.revision


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("direction", [0, 30, 120])
def test_stripe_angle_follows_the_projection(direction, rotation):
    projection = build_mowing_map_scene(
        garden(), style=map_render_style(rotation=rotation)
    ).projection
    theta = math.radians(direction)
    x1, y1 = projection.point_exact(500, 250)
    x2, y2 = projection.point_exact(
        500 - 100 * math.cos(theta), 250 + 100 * math.sin(theta)
    )
    drawn = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180
    difference = abs(drawn - stripe_angle(direction, rotation)) % 180
    assert min(difference, 180 - difference) < 1e-6
