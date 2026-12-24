"""Garden shapes in background pixels, for dashboards that draw their own map."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .map_geometry import Point, _signed_boundary_distance, polygon_label_point
from .map_projection import MapProjection
from .vector_map import DreameLawnMowerVectorMap, DreameLawnMowerVectorZone

# Edges repeat the lawn outlines in fine detail. A map with more points than
# this publishes its lawns without selectable edges instead of failing.
MAX_CONTOUR_POINTS = 20_000
# Enough to find the middle of a shape whose name the background does not draw.
MAX_LABEL_POINTS = 64


def mowing_map_geometry_json(
    vector_map: DreameLawnMowerVectorMap,
    projection: MapProjection,
    zone_labels: Mapping[int, Point],
) -> bytes:
    """Serialize lawns, edges, spots and obstacles in the background's canvas.

    ``zone_labels`` holds the points already found for the background's names.
    """

    def pixels(points: Sequence[tuple[int, int]]) -> list[Point]:
        exact = (projection.point_exact(x, y) for x, y in points)
        return [(round(x, 1), round(y, 1)) for x, y in exact]

    def area(
        shape: DreameLawnMowerVectorZone, label: Point | None = None
    ) -> dict[str, Any]:
        outline = pixels(shape.points)
        # A name's point is a whole pixel, which can fall outside a thin shape.
        if label is None or _signed_boundary_distance(label, outline) < 0:
            # The search visits every edge many times, so thin detailed outlines.
            step = -(-len(outline) // MAX_LABEL_POINTS)
            label = polygon_label_point(outline[::step])
            # A thinned outline can lose a notch that the label then lands in.
            if _signed_boundary_distance(label, outline) < 0:
                label = outline[0]
        return {
            "id": shape.zone_id,
            "name": shape.name,
            "area": round(shape.area, 1) if shape.area > 0 else None,
            "label": list(label),
            "points": outline,
        }

    contours = [entry for entry in vector_map.contours if len(entry.points) >= 3]
    if sum(len(entry.points) for entry in contours) > MAX_CONTOUR_POINTS:
        contours = []
    payload = {
        "schema_version": 1,
        "zones": [
            area(zone, zone_labels.get(zone.zone_id))
            for zone in vector_map.zones
            if len(zone.points) >= 3
        ],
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
