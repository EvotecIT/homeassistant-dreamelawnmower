"""Garden shapes in background pixels, for dashboards that draw their own map."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from .map_geometry import polygon_label_point
from .map_projection import MapProjection
from .vector_map import DreameLawnMowerVectorMap, DreameLawnMowerVectorZone

# Edges repeat the lawn outlines in fine detail. A map with more points than
# this publishes its lawns without selectable edges instead of failing.
MAX_CONTOUR_POINTS = 20_000


def mowing_map_geometry_json(
    vector_map: DreameLawnMowerVectorMap, projection: MapProjection
) -> bytes:
    """Serialize lawns, edges, spots and obstacles in the background's canvas."""

    def pixels(points: Sequence[tuple[int, int]]) -> list[list[float]]:
        return [
            [round(value, 1) for value in projection.point_exact(x, y)]
            for x, y in points
        ]

    def area(shape: DreameLawnMowerVectorZone) -> dict[str, Any]:
        label = polygon_label_point([projection.point(x, y) for x, y in shape.points])
        return {
            "id": shape.zone_id,
            "name": shape.name,
            "area": round(shape.area, 1) if shape.area > 0 else None,
            "label": list(label),
            "points": pixels(shape.points),
        }

    contours = [entry for entry in vector_map.contours if len(entry.points) >= 3]
    if sum(len(entry.points) for entry in contours) > MAX_CONTOUR_POINTS:
        contours = []
    payload = {
        "schema_version": 1,
        "zones": [area(zone) for zone in vector_map.zones if len(zone.points) >= 3],
        "spots": [
            area(spot) for spot in vector_map.spot_areas if len(spot.points) >= 3
        ],
        "contours": [
            {"id": list(entry.contour_id), "points": pixels(entry.points)}
            for entry in contours
        ],
        "forbidden": [
            pixels(entry.points)
            for entry in vector_map.forbidden_areas
            if len(entry.points) >= 3
        ],
        "paths": [
            pixels(entry.points) for entry in vector_map.paths if len(entry.points) >= 2
        ],
        "dock": pixels([vector_map.charger])[0] if vector_map.charger else None,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()


def stripe_angle(direction_degrees: int, rotation: int) -> int:
    """Return the stripe line's clockwise screen angle from horizontal.

    The renderer mirrors native X, so a saved mowing direction reads clockwise
    on the unrotated map and turns with the map's display rotation.
    """
    return (direction_degrees + rotation) % 180
