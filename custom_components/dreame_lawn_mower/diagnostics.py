"""Diagnostics for Dreame lawn mower."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import system_info
from homeassistant.loader import async_get_loaded_integration

from .const import DOMAIN
from .debug import DIAGNOSTIC_SCHEMA_VERSION, build_debug_payload
from .reporting import (
    build_coordinator_diagnostics,
    build_entity_diagnostics,
    build_report_context,
)
from .runtime_data import DreameLawnMowerConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: DreameLawnMowerConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    if getattr(entry, "runtime_data", None) is None:
        return {
            "diagnostic_schema_version": DIAGNOSTIC_SCHEMA_VERSION,
            "report_context": build_report_context(
                system_info=await system_info.async_get_system_info(hass),
                integration_version=async_get_loaded_integration(hass, DOMAIN).version,
                config_entry=entry,
            ),
            "coordinator": {"has_snapshot": False, "last_update_success": None},
        }
    coordinator = entry.runtime_data
    # Preserve the last failure and avoid contacting the mower during export.
    integration = async_get_loaded_integration(hass, DOMAIN)
    registry = er.async_get(hass)
    registry_entries = er.async_entries_for_config_entry(registry, entry.entry_id)
    recent_events = getattr(coordinator, "diagnostic_events", None)
    return build_debug_payload(
        entry_data=entry.data,
        entry_options=entry.options,
        snapshot=coordinator.data,
        device=coordinator.client._device,
        report_context=build_report_context(
            system_info=await system_info.async_get_system_info(hass),
            integration_version=integration.version,
            config_entry=entry,
        ),
        coordinator_diagnostics=build_coordinator_diagnostics(coordinator),
        entity_diagnostics=build_entity_diagnostics(
            registry_entries,
            hass.states.get,
        ),
        recent_events=recent_events.as_list() if recent_events is not None else [],
    )
