"""Describe cached property and heartbeat observations without inferring freshness."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .app_model_profiles import split_mower_model
from .app_protocol import (
    MOWER_RAW_STATUS_PROPERTY_KEY,
    decode_mower_status_blob,
    lidax_heartbeat_codes,
)
from .device_code_catalog import fault_catalog
from .device_code_guidance import mower_device_code_context
from .wire_values import normalize_byte_array


def _heartbeat_bits(device: Any, model: str | None) -> list[int] | None:
    properties = getattr(device, "realtime_properties", None)
    if not isinstance(properties, Mapping):
        return None
    row = properties.get(MOWER_RAW_STATUS_PROPERTY_KEY)
    if not isinstance(row, Mapping):
        return None
    result = row.get("code")
    if result is not None and (type(result) is not int or result != 0):
        return None
    raw = normalize_byte_array(row.get("value"))
    if not raw:
        return None
    parsed = split_mower_model(model)
    if parsed and parsed[:2] == ("mova", "g2529"):
        if lidax_heartbeat_codes(raw) is None:
            return None
    else:
        catalog = fault_catalog(model)
        extended = catalog in {"q2501", "g2541"} and len(raw) == 22
        if not catalog or (len(raw) != 20 and not extended):
            return None
        decoded = decode_mower_status_blob(
            raw, property_key=MOWER_RAW_STATUS_PROPERTY_KEY,
        )
        if (
            not decoded or not decoded.frame_valid
            or "unexpected_length" in decoded.notes
        ):
            return None
    # Retain bit 79 as an unknown observation. Operational decoders ignore it.
    flags = raw[1:11] + (raw[19:21] if len(raw) == 22 else ())
    return [
        index * 8 + bit
        for index, value in enumerate(flags)
        for bit in range(8)
        if value & (1 << bit)
    ]


def device_code_observations(snapshot: Any, device: Any) -> dict[str, Any]:
    """Group numeric observations by code. No codes here authorize a command."""
    model = getattr(getattr(snapshot, "descriptor", None), "model", None)
    bits = _heartbeat_bits(device, model)
    sources: dict[int, list[str]] = {}
    for key, channel in (
        ("raw_error_code", "raw_2.2"),
        ("realtime_error_code", "realtime_2.2"),
        ("_suppressed_error_code", "suppressed"),
    ):
        code = getattr(snapshot, key, None)
        if type(code) is int and code >= 0:
            sources.setdefault(code, []).append(channel)
    for code in bits or ():
        sources.setdefault(code, []).append("heartbeat_1.1")
    entries = []
    for code, channels in sorted(sources.items()):
        context = mower_device_code_context(code, model=model)
        if context is None:
            continue
        # A set bit is an observation even if the scalar registry treats
        # zero as an empty property. Do not label such a bit as a clear.
        unverified_zero = (
            code == 0 and "heartbeat_1.1" in channels
            and context["name"] == "no_device_code"
        )
        entries.append({
            "code": code,
            "channels": channels,
            "registry_name": context["name"] if not unverified_zero else None,
            "registry_tier": context["tier"] if not unverified_zero else "unknown",
            "catalog_source": context["catalog_source"],
            "app_evidence": context["app_evidence"],
            "possible_meanings": context["possible_meanings"],
        })
    return {
        "app_catalog": fault_catalog(model),
        "firmware": getattr(snapshot, "firmware_version", None),
        "heartbeat_bits": bits,
        "observations": entries,
    }
