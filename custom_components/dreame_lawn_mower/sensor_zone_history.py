"""Per-zone mowing history read from finished task session summaries."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.components.sensor import SensorEntity

from .control_options import current_zone_entries
from .dreame_lawn_mower_client.map_inventory import (
    selected_map_revision as selected_map_revision,
)
from .dreame_lawn_mower_client.zone_mowing_history import (
    ZoneMowingRecord,
    latest_zone_mowing,
)
from .entity import DreameLawnMowerEntity


def _iso(timestamp: int | None) -> str | None:
    if type(timestamp) is not int or not 0 <= timestamp <= 253402300799:
        return None
    return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(seconds=timestamp)).isoformat()


def zone_mowing_overview(
    zones: list[dict[str, Any]],
    sessions: Mapping[str, tuple[ZoneMowingRecord, ...]] | None,
    *,
    map_hash: str | None = None,
) -> list[dict[str, Any]]:
    """Return the current map's zones, least recently completed first.

    A zone with no completed mowing in the recent sessions comes first, in zone
    order; the others follow from the oldest completion to the newest.
    """
    latest = latest_zone_mowing(sessions or {}, map_hash=map_hash)
    overview: list[dict[str, Any]] = []
    for zone in zones:
        zone_id = zone.get("area_id")
        if not isinstance(zone_id, int):
            continue
        records = latest.get(zone_id, {})
        completed = records.get("completed")
        last = records.get("latest")
        overview.append(
            {
                "zone_id": zone_id,
                "label": zone.get("label"),
                "area_m2": zone.get("area_m2"),
                "last_completed_at": _iso(
                    completed.ended_at if completed is not None else None
                ),
                "last_status": last.status if last is not None else None,
                "last_session_at": _iso(
                    (last.ended_at or last.started_at) if last is not None else None
                ),
                "_order": (
                    completed is not None,
                    (completed.ended_at or 0) if completed is not None else 0,
                    zone_id,
                ),
            }
        )
    overview.sort(key=lambda item: item.pop("_order"))
    return overview


def current_zone_overview(coordinator: Any) -> list[dict[str, Any]]:
    """Zones of the selected map with their history, least recently mowed first.

    Shared by the sensor and the mowing automation so both read one order.
    """
    zones = current_zone_entries(
        coordinator.batch_device_data,
        coordinator.app_maps,
        getattr(coordinator, "vector_map_details", None),
        selected_map_index=coordinator.selected_map_index,
    )
    history = coordinator.zone_mowing_sessions
    return zone_mowing_overview(
        zones,
        history.sessions if history is not None else None,
        map_hash=selected_map_revision(
            coordinator.app_maps, coordinator.selected_map_index
        ),
    )


class DreameLawnMowerLeastRecentlyMowedZoneSensor(DreameLawnMowerEntity, SensorEntity):
    """Prioritize unknown zones, then the oldest confirmed mowing completion."""

    _unrecorded_attributes = frozenset({"zones"})

    _attr_translation_key = "least_recently_mowed_zone"
    _attr_icon = "mdi:calendar-clock-outline"

    def __init__(self, coordinator: Any) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._descriptor.unique_id}_least_recently_mowed_zone"

    def _overview(self) -> list[dict[str, Any]]:
        return current_zone_overview(self.coordinator)

    @property
    def available(self) -> bool:
        history = self.coordinator.zone_mowing_sessions
        overview = self._overview()
        return (
            self.coordinator.data is not None
            and history is not None
            and history.complete
            and history.attributable
            and bool(overview)
            # Require a confirmed completion on this revision, then prioritize
            # unknown zones so missing history does not permanently exclude them.
            # Unknown is a selection policy, not a claim about their actual dates.
            and any(item["last_completed_at"] is not None for item in overview)
        )

    @property
    def native_value(self) -> str | None:
        overview = self._overview()
        return overview[0]["label"] if self.available and overview else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        overview = self._overview()
        first = overview[0] if overview else {}
        history = self.coordinator.zone_mowing_sessions
        return {
            "zone_id": first.get("zone_id"),
            "last_completed_at": first.get("last_completed_at"),
            "zones": overview,
            "history_complete": history.complete if history is not None else False,
            "history_attributable": history.attributable
            if history is not None
            else False,
            "observed_sessions": len(history.sessions) if history is not None else 0,
            "unknown_zone_ids": [
                item["zone_id"]
                for item in overview
                if item["last_completed_at"] is None
            ],
        }
