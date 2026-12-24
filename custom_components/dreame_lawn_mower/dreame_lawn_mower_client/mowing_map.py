"""Private, bounded map backgrounds and current-session overlay contracts."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, cast

from .map_projection import MapProjection, vector_map_projection
from .map_visuals import MapRenderStyle
from .models import DreameLawnMowerStatusBlob
from .mowing_map_geometry import mowing_map_geometry_json
from .position_tracking import (
    POSITION_MAX_AGE_SECONDS,
    MowerPosition,
    map_position_identity,
)
from .vector_map import (
    DreameLawnMowerVectorMap,
    DreameLawnMowerVectorPath,
    DreameLawnMowerVectorZone,
    render_vector_map_png,
    zone_label_points,
)

MAX_SCENE_POINTS = 50_000
MAX_BACKGROUND_BYTES = 4 * 1024 * 1024
MAX_TRAIL_POINTS = 4096
# The Lovelace map card drops the WHOLE trail above this many segments
# (mowing-map-logic.ts): publish only the newest ones that fit.
MAX_TRAIL_SEGMENTS = 128


@dataclass(frozen=True, slots=True)
class ZoneLabel:
    """Where the background draws a zone's name, in native map units."""

    zone_id: int
    name: str
    label_x: int
    label_y: int

    def as_dict(self) -> dict[str, Any]:
        """Serialize the published zone label shape."""
        return {
            "zone_id": self.zone_id,
            "name": self.name,
            "label_x": self.label_x,
            "label_y": self.label_y,
        }


@dataclass(frozen=True, slots=True)
class MowingMapScene:
    """An immutable background whose revision excludes all runtime telemetry."""

    revision: str
    map_index: int
    map_id: int
    name: str
    image_png: bytes
    projection: MapProjection
    bounds: tuple[int, int, int, int]
    position_identity: str = ""
    charger: tuple[int, int] | None = None
    # The same background without zone names, for cards that draw their own.
    image_png_unlabeled: bytes = b""
    zone_labels: tuple[ZoneLabel, ...] = ()
    reported_track_segments: tuple[tuple[tuple[int, int], ...], ...] = ()
    # Serialized shapes for cards that draw the garden themselves.
    geometry_json: bytes = b""

    def contains(self, x: Any, y: Any) -> bool:
        """Accept finite native coordinates inside this map's bounding box."""
        return (
            _finite(x)
            and _finite(y)
            and self.bounds[0] <= x <= self.bounds[2]
            and self.bounds[1] <= y <= self.bounds[3]
        )


def build_mowing_map_scene(
    vector_map: DreameLawnMowerVectorMap,
    *,
    style: MapRenderStyle,
    label_scale: float = 1.0,
) -> MowingMapScene:
    """Render static geometry once; never label historical paths as coverage."""
    boundary = vector_map.boundary
    if boundary is None:
        raise ValueError("The current map has no drawable boundary.")
    shapes: tuple[DreameLawnMowerVectorZone | DreameLawnMowerVectorPath, ...] = (
        *vector_map.zones,
        *vector_map.paths,
        *vector_map.forbidden_areas,
        *vector_map.spot_areas,
    )
    point_count = sum(len(shape.points) for shape in shapes)
    point_count += len(vector_map.clean_points) + len(vector_map.cruise_points)
    if point_count > MAX_SCENE_POINTS:
        raise ValueError("The current map exceeds the interactive geometry budget.")
    # M_PATH records do not establish current-session cutting coverage. Keep
    # them out of the immutable background and use observed runtime tracks only.
    background = replace(vector_map, mow_paths=(), maps={})
    # Garden geometry is not a cut-area mask. Keep it subdued and let the host
    # theme show through, while retaining zone hues and all safety overlays.
    interactive_style = replace(
        style,
        # The real-scene photo is a separate layer the card can switch.
        real_scene=None,
        background=(0, 0, 0, 0),
        zone_fills=tuple((*color[:3], min(color[3], 64)) for color in style.zone_fills),
        zone_pattern="solid",
    )
    image_png = render_vector_map_png(
        background, style=interactive_style, label_scale=label_scale
    )
    image_png_unlabeled = render_vector_map_png(
        background, style=interactive_style, label_scale=label_scale,
        zone_labels=False,
    )
    if (
        not image_png
        or len(image_png) > MAX_BACKGROUND_BYTES
        or not image_png_unlabeled
        or len(image_png_unlabeled) > MAX_BACKGROUND_BYTES
    ):
        raise ValueError("The current map background is unavailable or too large.")
    projection = vector_map_projection(
        boundary.x1, boundary.y1, boundary.x2, boundary.y2, rotation=style.rotation
    )
    zone_labels = []
    label_pixels = {}
    for zone, pixel in zone_label_points(background, projection.point):
        # The renderer's own label point, mapped back to native units.
        native_x, native_y = projection.native_point(*pixel)
        label_pixels[zone.zone_id] = pixel
        zone_labels.append(
            ZoneLabel(zone.zone_id, zone.name, round(native_x), round(native_y))
        )
    identity = f"{vector_map.map_index}:{vector_map.map_id}:{style.rotation}:".encode()
    # Edges and areas can change without changing a pixel of the background.
    geometry_json = mowing_map_geometry_json(background, projection, label_pixels)
    revision = hashlib.sha256(identity + image_png + geometry_json).hexdigest()
    return MowingMapScene(
        revision,
        vector_map.map_index,
        vector_map.map_id,
        vector_map.name,
        image_png,
        projection,
        (boundary.x1, boundary.y1, boundary.x2, boundary.y2),
        map_position_identity(vector_map),
        vector_map.charger,
        image_png_unlabeled,
        tuple(zone_labels),
        geometry_json=geometry_json,
    )


def mowing_map_overlay(
    scene: MowingMapScene,
    blob: DreameLawnMowerStatusBlob | None,
    *,
    map_index: int | None,
    active: bool,
    track_segments: Sequence[Sequence[tuple[int, int]]] = (),
    now: datetime | None = None,
    retained_position: MowerPosition | None = None,
    docked: bool = False,
    paused_track_segments: Sequence[Sequence[tuple[int, int]]] = (),
    allow_reported_path: bool = False,
) -> dict[str, Any]:
    """Project fresh, identity-matched telemetry without fetching or rendering.

    The session trail follows the published marker: it stays visible while the
    marker was measured within the live window, even when the newest packet
    carries no pose, so a viewer does not see the trail blink away between
    position packets. Stale or differently scoped evidence still hides it.
    """
    now = now or datetime.now(UTC)
    result = _mowing_map_marker(
        scene, blob, map_index=map_index, now=now,
        retained_position=retained_position, docked=docked,
    )
    if (
        active
        and map_index == scene.map_index
        and _position_recently_observed(result, now)
    ):
        result["trail"] = _project_trail(scene, track_segments)
    # The authenticated scene is not cacheable. Its clock lets clients age
    # the overlay independently of any difference between browser and HA clocks.
    result["generated_at"] = now.isoformat()
    if not result["trail"]:
        if paused_track_segments:
            result["trail"] = _project_trail(scene, paused_track_segments)
            result["trail_status"] = "paused"
        elif allow_reported_path:
            # Older schema-v1 cards label the legacy trail as the current run.
            result["reported_trail"] = _project_trail(
                scene, scene.reported_track_segments,
            )
        if (
            (result["trail"] or result.get("reported_trail"))
            and result["updated_at"] is None
        ):
            result["updated_at"] = result["generated_at"]
    return result


def _mowing_map_marker(
    scene: MowingMapScene,
    blob: DreameLawnMowerStatusBlob | None,
    *,
    map_index: int | None,
    now: datetime | None = None,
    retained_position: MowerPosition | None = None,
    docked: bool = False,
) -> dict[str, Any]:
    """Project the marker from fresh, identity-matched telemetry.

    A movement trail is not a cut-area mask. Missing, stale, out-of-bounds or
    differently scoped evidence deliberately produces no live marker; the
    caller attaches the trail only to a recently measured marker.
    """
    result: dict[str, Any] = {
        "position": None,
        "trail": [],
        "updated_at": None,
        "position_status": "unavailable",
        "coverage_available": False,
        "trail_kind": "observed_movement",
        "max_age_seconds": POSITION_MAX_AGE_SECONDS,
        "docked": docked,
        "position_observed_at": None,
    }
    if retained_position is not None and (
        retained_position.map_index != scene.map_index
        or not scene.contains(retained_position.x, retained_position.y)
    ):
        retained_position = None
    if retained_position is not None and scene.contains(
        retained_position.x, retained_position.y
    ):
        px, py = scene.projection.point(retained_position.x, retained_position.y)
        result.update(retained_position.details())
        result["position"] = {
            "x": px,
            "y": py,
            "heading": (
                scene.projection.heading(retained_position.heading)
            )
            if retained_position.heading is not None
            else None,
        }
        # Current markers expire against their measurement, never a refreshed
        # assessment. Only explicitly retained labels use the assessment time.
        result["updated_at"] = (
            result["position_observed_at"]
            if retained_position.status == "current"
            else (now or datetime.now(UTC)).isoformat()
        )
    if map_index != scene.map_index:
        if retained_position is None:
            result["position_status"] = "map_mismatch"
        return result
    if blob is None or not blob.frame_valid:
        return result
    try:
        updated = datetime.fromisoformat(blob.received_at or "")
        if updated.tzinfo is None:
            return result
        age = ((now or datetime.now(UTC)) - updated).total_seconds()
    except (ValueError, TypeError, OverflowError):
        return result
    if not -5 <= age <= POSITION_MAX_AGE_SECONDS:
        if retained_position is None:
            result["position_status"] = "stale"
        return result
    if retained_position is None:
        result["updated_at"] = updated.isoformat()
    x, y = blob.candidate_runtime_pose_x, blob.candidate_runtime_pose_y
    if retained_position is None and scene.contains(x, y):
        px, py = scene.projection.point(cast(float, x), cast(float, y))
        heading = blob.candidate_runtime_heading_deg
        result["position"] = {
            "x": px,
            "y": py,
            # The native X mirror reverses yaw. Screen angles are clockwise
            # from up, matching an upright SVG marker's rotation convention.
            "heading": scene.projection.heading(cast(float, heading))
            if _finite(heading)
            else None,
        }
        result["position_status"] = "current"
        result["position_observed_at"] = updated.isoformat()
    elif retained_position is None:
        result["position_status"] = "out_of_bounds"
    return result


def _project_trail(
    scene: MowingMapScene,
    track_segments: Sequence[Sequence[tuple[int, int]]],
) -> list[list[list[int]]]:
    """Retain recent segments, never joining across invalid points or gaps."""
    remaining = MAX_TRAIL_POINTS
    retained: list[list[list[int]]] = []
    for segment in reversed(track_segments):
        if remaining < 2:
            break
        part: list[list[int]] = []
        parts: list[list[list[int]]] = []
        for point in segment[-remaining:]:
            if len(point) == 2 and scene.contains(*point):
                part.append(list(scene.projection.point(*point)))
            else:
                if len(part) >= 2:
                    parts.append(part)
                part = []
        if len(part) >= 2:
            parts.append(part)
        remaining -= sum(len(part) for part in parts)
        retained[0:0] = parts
    return retained[-MAX_TRAIL_SEGMENTS:]


def _position_recently_observed(result: dict[str, Any], now: datetime | None) -> bool:
    """Return whether the published marker was measured within the live window."""
    if result["position_status"] not in ("current", "last_known"):
        return False
    try:
        observed = datetime.fromisoformat(result["position_observed_at"] or "")
    except (ValueError, TypeError):
        return False
    if observed.tzinfo is None:
        return False
    age = ((now or datetime.now(UTC)) - observed).total_seconds()
    return -5 <= age <= POSITION_MAX_AGE_SECONDS


def _finite(value: Any) -> bool:
    """Reject booleans, missing values and non-finite numeric telemetry."""
    return (isinstance(value, int) and not isinstance(value, bool)) or (
        isinstance(value, float) and math.isfinite(value)
    )
