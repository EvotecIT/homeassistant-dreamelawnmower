"""Property reconciliation and state-transition callbacks for the legacy device."""

from __future__ import annotations
import logging
import time
import json
import re
import copy
import zlib
import base64
import traceback
from datetime import datetime
from random import randrange
from threading import RLock, Timer
from typing import Any, Optional
from collections.abc import Callable, Generator
from .device_action_plan import ActionDelay, ActionRequest, PropertyRequest, PropertyReadRequest, PropertyResponse, MapProperties, DeviceReconnect, DevicePlanEffect, run_device_plan

from .app_protocol import (
    MOWER_BLUETOOTH_PROPERTY_KEY,
    MOWER_RAW_STATUS_PROPERTY_KEY,
    MOWER_RUNTIME_STATUS_PROPERTY_KEY,
    MOWER_STATE_PROPERTY_KEY,
    MOWER_TASK_PROPERTY_KEY,
    MOWER_TIME_PROPERTY_KEY,
    lidax_heartbeat_codes,
    meaningful_state_update,
    mower_realtime_property_name,
    mower_state_key,
)
from .device_property_read import (
    DRIVE_SAFETY_PROPERTIES,
    TASK_DECISION_PROPERTIES,
    build_device_property_request,
    lidax_clear_error,
)
from .device_context import _DreameMowerDeviceContext
from .device_code_semantics import (
    MowerDeviceCodeTier,
    mower_device_code_definition,
    mower_device_code_name,
)
from .device_types import (
    PIID,
    DIID,
    ACTION_AVAILABILITY,
    PROPERTY_AVAILABILITY,
    DreameMowerProperty,
    DreameMowerAutoSwitchProperty,
    DreameMowerStrAIProperty,
    DreameMowerAIProperty,
    DreameMowerPropertyMapping,
    DreameMowerAction,
    DreameMowerActionMapping,
    DreameMowerChargingStatus,
    DreameMowerTaskStatus,
    DreameMowerState,
    DreameMowerStateOld,
    DreameMowerStatus,
    DreameMowerRelocationStatus,
    DreameMowerCleaningMode,
    DreameMowerStreamStatus,
    DreameMowerVoiceAssistantLanguage,
    DreameMowerWiderCornerCoverage,
    DreameMowerSecondCleaning,
    DreameMowerCleaningRoute,
    DreameMowerCleanGenius,
    DreameMowerTaskType,
    DreameMapRecoveryStatus,
    DreameMapBackupStatus,
    DreameMowerDeviceCapability,
    DirtyData,
    RobotType,
    Shortcut,
    ShortcutTask,
    ObstacleType,
    GoToZoneSettings,
    PathType,
    ATTR_ACTIVE_AREAS,
    ATTR_ACTIVE_POINTS,
    ATTR_ACTIVE_SEGMENTS,
    ATTR_PREDEFINED_POINTS,
    ATTR_ACTIVE_CRUISE_POINTS,
)
from .map_types import (
    CleaningHistory,
    CleanupMethod,
    Coordinate,
    MapData,
    Path,
    Segment,
)
from .const import (
    STATE_UNKNOWN,
    STATE_UNAVAILABLE,
    CLEANING_MODE_CODE_TO_NAME,
    CHARGING_STATUS_CODE_TO_NAME,
    RELOCATION_STATUS_CODE_TO_NAME,
    TASK_STATUS_CODE_TO_NAME,
    STATE_CODE_TO_STATE,
    STATUS_CODE_TO_NAME,
    STREAM_STATUS_TO_NAME,
    WIDER_CORNER_COVERAGE_TO_NAME,
    SECOND_CLEANING_TO_NAME,
    CLEANING_ROUTE_TO_NAME,
    CLEANGENIUS_TO_NAME,
    FLOOR_MATERIAL_CODE_TO_NAME,
    FLOOR_MATERIAL_DIRECTION_CODE_TO_NAME,
    SEGMENT_VISIBILITY_CODE_TO_NAME,
    VOICE_ASSISTANT_LANGUAGE_TO_NAME,
    TASK_TYPE_TO_NAME,
    CONSUMABLE_TO_LIFE_WARNING_DESCRIPTION,
    PROPERTY_TO_NAME,
    DEVICE_KEY,
    DREAME_MODEL_CAPABILITIES,
    ATTR_CHARGING,
    ATTR_MOWER_STATE,
    ATTR_DND,
    ATTR_SHORTCUTS,
    ATTR_CLEANING_SEQUENCE,
    ATTR_STARTED,
    ATTR_PAUSED,
    ATTR_RUNNING,
    ATTR_RETURNING_PAUSED,
    ATTR_RETURNING,
    ATTR_MAPPING,
    ATTR_MAPPING_AVAILABLE,
    ATTR_ZONES,
    ATTR_CURRENT_SEGMENT,
    ATTR_SELECTED_MAP,
    ATTR_ID,
    ATTR_NAME,
    ATTR_ICON,
    ATTR_ORDER,
    ATTR_STATUS,
    ATTR_DID,
    ATTR_CLEANING_MODE,
    ATTR_COMPLETED,
    ATTR_CLEANING_TIME,
    ATTR_TIMESTAMP,
    ATTR_CLEANED_AREA,
    ATTR_CLEANGENIUS,
    ATTR_CRUISING_TIME,
    ATTR_CRUISING_TYPE,
    ATTR_MAP_INDEX,
    ATTR_MAP_NAME,
    ATTR_NEGLECTED_SEGMENTS,
    ATTR_INTERRUPT_REASON,
    ATTR_CLEANUP_METHOD,
    ATTR_SEGMENT_CLEANING,
    ATTR_ZONE_CLEANING,
    ATTR_SPOT_CLEANING,
    ATTR_CRUSING,
    ATTR_HAS_SAVED_MAP,
    ATTR_HAS_TEMPORARY_MAP,
    ATTR_CAPABILITIES,
)
from .exceptions import (
    DeviceUpdateFailedException,
    InvalidActionException,
    InvalidValueException,
)
from .protocol import DreameMowerProtocol
from .map_manager import DreameMapMowerMapManager
from .map_decoder import DreameMowerMapDecoder
from .mowing_preferences import MOWING_PREFERENCE_PROPERTY_KEY
from .notice_events import remember_notice_events
from .map_switch_events import is_map_switch_announcement
from .models import heartbeat_reports_fault

_LOGGER = logging.getLogger(__name__)

_EXTERNAL_REALTIME_UPDATE_KEYS = frozenset(
    {
        MOWER_RUNTIME_STATUS_PROPERTY_KEY,
        MOWER_BLUETOOTH_PROPERTY_KEY,
        MOWER_TASK_PROPERTY_KEY,
        MOWER_TIME_PROPERTY_KEY,
    }
)
_EXTERNAL_REALTIME_ANNOUNCEMENT_KEYS = frozenset(
    {
        MOWER_TIME_PROPERTY_KEY,
        MOWING_PREFERENCE_PROPERTY_KEY,
    }
)


class _DreameMowerDeviceStateMixin(_DreameMowerDeviceContext):
    _task_state_changed_at: float | None = None
    _task_announcement_at: float | None = None

    def _connected_callback(self) -> None:
        if not self._ready:
            return
        receiver = getattr(self, "_native_connected_receiver", None)
        if receiver is not None:
            receiver()
            return
        self._apply_connected_callback()

    def _apply_connected_callback(self, generation: int | None = None) -> None:
        with self._state_lock:
            # A clean-session MQTT reconnect is a new ordering epoch. The
            # mower can complete one task and start another while disconnected,
            # so timestamps from the prior transport session cannot establish
            # freshness between state, task, and settings properties.
            self._mqtt_generation = (
                getattr(self, "_mqtt_generation", 0) + 1
                if generation is None else generation
            )
            self._pending_property_callbacks = []
            self.realtime_properties.clear()
            # A fault can recur while disconnected. The refresh after connecting
            # reads the heartbeat again.
            self._heartbeat_codes = None
            self.last_realtime_message = None
            if getattr(self, "_notice_events", None) is not None:
                self._notice_events.reset_connection()
        _LOGGER.info("Requesting properties after connect")
        self.schedule_update(2, True)

    def _message_callback(self, message: dict[str, Any]) -> None:
        if self._native_message_receiver is not None:
            self._native_message_receiver(message)
            return
        mqtt_received_monotonic = time.monotonic()
        with self._state_lock:
            run_device_plan(
                self, self._message_plan(
                    message, mqtt_received_monotonic=mqtt_received_monotonic,
                ),
            )

    def _message_plan(
        self, message: dict[str, Any], *, mqtt_received_monotonic: float | None = None,
        on_state: Callable[[], None] | None = None,
    ) -> Generator[DevicePlanEffect, Any, None]:
        """Apply message state before I/O; notify after its maps are applied."""
        if not self._ready:
            return

        _LOGGER.debug("Message Callback: %s", message)
        received_at = self._remember_realtime_message(message)

        if "method" in message:
            self.available = True
            if message["method"] == "properties_changed" and "params" in message:
                params = []
                map_params = []
                external_realtime_changed = False
                fault_was_cleared = self._cached_fault_cleared()
                for param in message["params"]:
                    matched_property = None
                    properties = [prop for prop in DreameMowerProperty]
                    for prop in properties:
                        if prop in self.property_mapping:
                            mapping = self.property_mapping[prop]
                            _LOGGER.debug("Mapping: %s", mapping)
                            if (
                                "aiid" not in mapping
                                and param["siid"] == mapping["siid"]
                                and param["piid"] == mapping["piid"]
                            ):
                                matched_property = prop
                                if prop in self._default_properties:
                                    param["did"] = str(prop.value)
                                    param.setdefault("code", 0)
                                    params.append(param)
                                elif (
                                    prop is DreameMowerProperty.OBJECT_NAME
                                    or prop is DreameMowerProperty.MAP_DATA
                                    or prop is DreameMowerProperty.ROBOT_TIME
                                    or prop is DreameMowerProperty.OLD_MAP_DATA
                                ):
                                    map_params.append(param)
                                break
                    external_realtime_changed = (
                        self._remember_realtime_property(
                            param,
                            matched_property,
                            mqtt_received_monotonic=mqtt_received_monotonic,
                            on_state=on_state,
                        )
                        or external_realtime_changed
                    )
                known_property_changed = yield from self._handle_properties_plan(
                    params, notify=False, received_at=received_at,
                    observed_monotonic=mqtt_received_monotonic,
                )
                if len(map_params) and self._map_manager:
                    yield MapProperties(self._map_manager, map_params)
                notice_announced = bool(
                    self.last_realtime_message is not None
                    and remember_notice_events(self, self.last_realtime_message)
                )
                if (
                    known_property_changed
                    or external_realtime_changed
                    or notice_announced
                    or self._cached_fault_cleared() != fault_was_cleared
                ):
                    self._property_changed()

    def _handle_properties(
        self, properties: object, *, notify: bool = True,
        received_at: float | None = None,
    ) -> bool:
        with self._state_lock:
            return run_device_plan(self, self._handle_properties_plan(
                properties, notify=notify, received_at=received_at,
            ))

    def _deliver_property_callbacks_plan(
        self, callbacks: list[tuple[Callable[[Any], None], Any]],
    ) -> Generator[DevicePlanEffect, Any, None]:
        """Retain unstarted transitions when a callback stops this application."""
        generation = getattr(self, "_mqtt_generation", 0)
        for index, (listener, previous_value) in enumerate(callbacks):
            try:
                yield from self._property_callback_plan(listener, previous_value)
            except BaseException:
                # The active listener may already have sent a write. Never
                # replay it; retain only listeners whose execution has not begun.
                # Nested applications retain their own tail before this one.
                # Reconnect invalidates suspended transitions too; closing an
                # old plan must not enqueue its tail into the new connection.
                if generation == getattr(self, "_mqtt_generation", 0):
                    pending = getattr(self, "_pending_property_callbacks", [])
                    pending.extend(callbacks[index + 1:])
                    self._pending_property_callbacks = pending
                raise

    def _property_callback_plan(
        self, callback: Callable[[Any], None], previous_value: Any,
    ) -> Generator[DevicePlanEffect, Any, None]:
        """Run owned network callbacks as plans, preserving external listeners."""
        if getattr(callback, "__self__", None) is self:
            for name in (
                "_task_status_changed", "_status_changed", "_cleaning_mode_changed",
                "_map_recovery_status_changed", "_map_backup_status_changed", "_error_changed",
            ):
                if getattr(callback, "__func__", None) is getattr(_DreameMowerDeviceStateMixin, name):
                    yield from getattr(self, f"{name}_plan")(previous_value)
                    return
        callback(previous_value)

    def _handle_properties_plan(
        self, properties: object, *, notify: bool = True,
        received_at: float | None = None, observed_monotonic: float | None = None,
        authoritative_batch: bool = False,
    ) -> Generator[DevicePlanEffect, Any, bool]:
        """Apply cached values before ordered, potentially asynchronous listeners."""
        if not isinstance(properties, list | tuple):
            _LOGGER.debug(
                "Ignoring invalid property response of type %s",
                type(properties).__name__,
            )
            return False
        pending = getattr(self, "_pending_property_callbacks", [])
        self._pending_property_callbacks = []
        changed = bool(pending)
        callbacks: list[tuple[Callable[[Any], None], Any]] = list(pending)
        for prop in properties:
            if not isinstance(prop, dict):
                continue
            did = int(prop["did"])
            property_enum = self._property_enum_from_payload(prop, did)
            data_id = property_enum.value if property_enum is not None else did
            if not authoritative_batch and property_enum in TASK_DECISION_PROPERTIES:
                # External reports supersede scheduled decisions even when
                # repeated or discarded. Local optimistic updates do not.
                self._task_announcement_at = time.monotonic()
            property_name = self._property_name(data_id)
            if property_enum is None:
                self._remember_unknown_property(did, prop)
            if prop["code"] == 0 and "value" in prop:
                value = prop["value"]
                if property_enum is DreameMowerProperty.ERROR and value is not None:
                    observed_at = (
                        time.monotonic() if observed_monotonic is None
                        else observed_monotonic
                    )
                    last_fault_at = getattr(self, "_error_observed_at", None)
                    if last_fault_at is not None and observed_at < last_fault_at:
                        # An older reply must not replace a newer announcement.
                        continue
                    if not lidax_clear_error(value) or (
                        value == 0
                        and getattr(getattr(self, "info", None), "model", None)
                        in {"dreame.mower.g2540d", "g2540d"}
                    ):
                        # A repeated code is new evidence even when it is unchanged.
                        self._error_observed_at = observed_at
                if data_id in self._dirty_data:
                    updated_at = self._dirty_data[data_id].update_time
                    if (
                        self._dirty_data[data_id].value != value
                        and updated_at is not None
                        and time.time() - updated_at < self._discard_timeout
                    ):
                        _LOGGER.info(
                            "Property %s Value Discarded: %s <- %s",
                            property_name,
                            self._dirty_data[data_id].value,
                            value,
                        )
                        continue
                    del self._dirty_data[data_id]

                current_value = self.data.get(data_id)

                if current_value != value:
                    # Do not call external listener when map and json properties changed
                    if not (
                        data_id == DreameMowerProperty.MAP_LIST.value
                        or data_id == DreameMowerProperty.RECOVERY_MAP_LIST.value
                        or data_id == DreameMowerProperty.MAP_DATA.value
                        or data_id == DreameMowerProperty.OBJECT_NAME.value
                        or data_id == DreameMowerProperty.AUTO_SWITCH_SETTINGS.value
                        or data_id == DreameMowerProperty.AI_DETECTION.value
                        # or did == DreameMowerProperty.SELF_TEST_STATUS.value
                    ):
                        changed = True
                    custom_property = (
                        data_id == DreameMowerProperty.AUTO_SWITCH_SETTINGS.value
                        or data_id == DreameMowerProperty.AI_DETECTION.value
                        or data_id == DreameMowerProperty.MAP_LIST.value
                        or data_id == DreameMowerProperty.SERIAL_NUMBER.value
                    )
                    if not custom_property:
                        if current_value is not None:
                            _LOGGER.debug(
                                "Property %s Changed: %s -> %s",
                                property_name,
                                current_value,
                                value,
                            )
                        else:
                            _LOGGER.debug(
                                "Property %s Added: %s",
                                property_name,
                                value,
                            )
                    self.data[data_id] = value
                    if property_enum in TASK_DECISION_PROPERTIES:
                        self._task_state_changed_at = (
                            time.time() if received_at is None else received_at
                        )
                    if data_id in self._property_update_callback:
                        _LOGGER.debug(
                            "Property %s Callbacks: %s",
                            property_name,
                            self._property_update_callback[data_id],
                        )
                        for callback in self._property_update_callback[data_id]:
                            if not self._ready and custom_property:
                                yield from self._property_callback_plan(callback, current_value)
                            else:
                                callbacks.append((callback, current_value))
            else:
                _LOGGER.debug("Property %s Not Available", property_name)

        if not self._ready:
            self.capability.refresh(
                json.loads(zlib.decompress(base64.b64decode(DREAME_MODEL_CAPABILITIES), zlib.MAX_WBITS | 32))
            )

        yield from self._deliver_property_callbacks_plan(callbacks)

        if changed:
            self._last_change = time.time()
            if self._ready and notify:
                self._property_changed()

        if not self._ready:
            if self._protocol.dreame_cloud:
                self._discard_timeout = 5

            self.status.segment_cleaning_mode_list = self.status.cleaning_mode_list.copy()

            if self.capability.cleaning_route:
                if (
                    self.status.cleaning_mode == DreameMowerCleaningMode.MOWING
                ):
                    new_list = CLEANING_ROUTE_TO_NAME.copy()
                    new_list.pop(DreameMowerCleaningRoute.DEEP)
                    new_list.pop(DreameMowerCleaningRoute.INTENSIVE)
                    self.status.cleaning_route_list = {v: k for k, v in new_list.items()}
                    new_list = CLEANING_ROUTE_TO_NAME.copy()
                    if self.capability.segment_slow_clean_route:
                        new_list.pop(DreameMowerCleaningRoute.QUICK)
                    self.status.segment_cleaning_route_list = {v: k for k, v in new_list.items()}

            for p in dir(self.capability):
                if not p.startswith("__") and not callable(getattr(self.capability, p)):
                    val = getattr(self.capability, p)
                    if isinstance(val, bool) and val:
                        _LOGGER.debug("Capability %s", p.upper())

        return changed

    def _property_enum(self, did: int) -> DreameMowerProperty | None:
        """Return the known property enum for a device property id."""
        try:
            return DreameMowerProperty(did)
        except ValueError:
            return None

    def _property_enum_from_payload(
        self,
        payload: dict[str, Any],
        did: int,
    ) -> DreameMowerProperty | None:
        """Return the known property enum for a payload.

        Some MOVA mower cloud responses use generated negative ``did`` values
        even for standard properties. In that case the siid/piid pair is still
        authoritative and lets us update the normal property cache.
        """
        property_enum = self._property_enum(did)
        if property_enum is not None:
            return property_enum

        siid = payload.get("siid")
        piid = payload.get("piid")
        if siid is None or piid is None:
            return None

        for prop, mapping in self.property_mapping.items():
            if (
                "aiid" not in mapping
                and siid == mapping["siid"]
                and piid == mapping["piid"]
            ):
                return prop
        return None

    def _property_name(self, did: int) -> str:
        """Return a safe log/debug name for a property id."""
        property_enum = self._property_enum(did)
        if property_enum is not None:
            return property_enum.name
        return f"UNKNOWN_{did}"

    def _remember_unknown_property(self, did: int, payload: dict[str, Any]) -> None:
        """Store unknown property payloads for diagnostics instead of crashing."""
        self.unknown_properties[did] = {
            "did": did,
            "code": payload.get("code"),
            "siid": payload.get("siid"),
            "piid": payload.get("piid"),
            "value": payload.get("value"),
            "last_seen": time.time(),
        }

    def _remember_realtime_message(self, message: dict[str, Any]) -> float:
        """Store the last realtime payload for diagnostics."""
        received_at = time.time()
        self.last_realtime_message = {
            "received_at": received_at,
            "message": copy.deepcopy(message),
        }
        return received_at

    def _remember_realtime_property(
        self,
        payload: dict[str, Any],
        property_enum: DreameMowerProperty | None,
        *,
        mqtt_received_monotonic: float | None = None,
        on_state: Callable[[], None] | None = None,
    ) -> bool:
        """Store an MQTT property and report relevant external state changes."""
        siid = payload.get("siid")
        piid = payload.get("piid")
        if siid is None or piid is None:
            return False

        key = f"{siid}.{piid}"
        previous_entry = self.realtime_properties.get(key)
        previous_value = (
            previous_entry.get("value")
            if isinstance(previous_entry, dict)
            else None
        )
        value = copy.deepcopy(payload.get("value"))
        property_name = (
            property_enum.name
            if property_enum is not None
            else mower_realtime_property_name(key)
        )
        received_at = (
            self.last_realtime_message.get("received_at")
            if isinstance(self.last_realtime_message, dict)
            else None
        )
        received_at = (
            received_at
            if isinstance(received_at, (int, float))
            else time.time()
        )
        previous_changed_at = (
            previous_entry.get("changed_at", previous_entry.get("last_seen"))
            if isinstance(previous_entry, dict)
            else None
        )
        changed_at = (
            previous_changed_at
            if previous_value == value
            and isinstance(previous_changed_at, (int, float))
            and (
                key != "2.50"
                or isinstance(previous_entry, dict)
                and (previous_entry.get("code") in (None, 0))
                == (payload.get("code") in (None, 0))
            )
            else received_at
        )
        entry = {
            "siid": siid,
            "piid": piid,
            "did": payload.get("did"),
            "code": payload.get("code"),
            "value": value,
            "property_name": property_name,
            "last_seen": received_at,
            "changed_at": changed_at,
        }
        if (
            mqtt_received_monotonic is not None
            and (key in (MOWER_STATE_PROPERTY_KEY, MOWER_RAW_STATUS_PROPERTY_KEY)
                 or property_enum in DRIVE_SAFETY_PROPERTIES)
        ):
            entry["mqtt_received_monotonic"] = mqtt_received_monotonic
        if key == MOWER_STATE_PROPERTY_KEY:
            active_states = {"mowing", "paused", "error"}
            info = getattr(self, "info", None)
            model = getattr(info, "model", None) if info else None
            current_state = mower_state_key(value, model=model)
            previous_state = mower_state_key(previous_value, model=model)
            active_session_started_at = None
            if current_state in active_states:
                previous_session_started_at = (
                    previous_entry.get(
                        "active_session_started_at",
                        previous_entry.get(
                            "changed_at",
                            previous_entry.get("last_seen"),
                        ),
                    )
                    if isinstance(previous_entry, dict)
                    else None
                )
                active_session_started_at = (
                    previous_session_started_at
                    if previous_state in active_states
                    and isinstance(previous_session_started_at, (int, float))
                    else received_at
                )
            entry["active_session_started_at"] = active_session_started_at
        self.realtime_properties[key] = entry
        if key == MOWER_RAW_STATUS_PROPERTY_KEY and mqtt_received_monotonic is not None:
            codes = (
                lidax_heartbeat_codes(value)
                if payload.get("code") in (None, 0) else None
            )
            latest = getattr(self, "_heartbeat_codes", None)
            if latest is None or latest[0] <= mqtt_received_monotonic:
                # An unreadable frame still supersedes older reads.
                self._heartbeat_codes = (mqtt_received_monotonic, codes)
        if meaningful_state_update(key, payload.get("code"), value):
            self._last_state_refresh = time.monotonic()
            if on_state is not None:
                on_state()
        switch_changed = is_map_switch_announcement(key, value) and (
            key == "1.50" or changed_at != previous_changed_at
        )
        return switch_changed or key in _EXTERNAL_REALTIME_ANNOUNCEMENT_KEYS or (
            key in _EXTERNAL_REALTIME_UPDATE_KEYS and previous_value != value
        )

    def _cached_fault_cleared(self) -> bool:
        """Return whether a later heartbeat no longer reports the cached fault."""
        info = getattr(self, "info", None)
        return heartbeat_reports_fault(
            self,
            model=getattr(info, "model", None) if info else None,
            error_code=self.data.get(DreameMowerProperty.ERROR.value),
        ) is False

    def _request_properties(
        self,
        properties: list[DreameMowerProperty] | None = None,
        *,
        deadline: float | None = None,
        require_fresh_state: bool = False,
    ) -> bool:
        """Request properties from the device."""
        return run_device_plan(self, self._request_properties_plan(
            properties, deadline=deadline, require_fresh_state=require_fresh_state,
        ))

    def _request_properties_plan(
        self, properties: list[DreameMowerProperty] | None = None, *,
        deadline: float | None = None, require_fresh_state: bool = False,
    ) -> Generator[PropertyReadRequest | PropertyResponse, Any, bool]:
        """Select and apply properties around an owned transport operation."""
        if not properties:
            properties = self._default_properties

        property_list = build_device_property_request(
            properties, self.property_mapping, self.data,
            ready=self._ready, require_fresh_state=require_fresh_state,
        )

        results = yield PropertyReadRequest(property_list, deadline)
        changed: bool = yield PropertyResponse(results, require_fresh_state)
        return changed

    def _update_status(self, task_status: DreameMowerTaskStatus, status: DreameMowerStatus) -> None:
        """Update status properties on memory for map renderer to update the image before action is sent to the device."""
        if task_status is not DreameMowerTaskStatus.COMPLETED:
            new_state = DreameMowerState.MOWING
            self._update_property(DreameMowerProperty.STATE, new_state.value)

        self._update_property(DreameMowerProperty.STATUS, status.value)
        self._update_property(DreameMowerProperty.TASK_STATUS, task_status.value)

    def _update_property(self, prop: DreameMowerProperty, value: Any) -> Any:
        """Update device property on memory and notify listeners."""
        if prop in self.property_mapping:
            if (
                not self.capability.new_state
                and prop == DreameMowerProperty.STATE
                and int(value) > 18
                and value in DreameMowerState._value2member_map_
            ):
                state_name = DreameMowerState(value).name
                if state_name in DreameMowerStateOld.__members__:
                    old_state = DreameMowerStateOld[state_name]
                    value = int(old_state)
            current_value = self.get_property(prop)
            if current_value != value:
                did = prop.value
                self.data[did] = value
                if prop in TASK_DECISION_PROPERTIES:
                    self._task_state_changed_at = time.time()
                if did in self._property_update_callback:
                    for callback in self._property_update_callback[did]:
                        callback(current_value)

                self._property_changed()
                return current_value if current_value is not None else value
        return None

    def _map_property_changed(self, previous_property: Any = None) -> None:
        """Update last update time of the map when a property associated with rendering map changed."""
        if self._map_manager and previous_property is not None:
            self._map_manager.editor.refresh_map()

    def _map_list_changed(self, previous_map_list: Any = None) -> None:
        """Update map list object name on map manager map list property when changed"""
        if self._map_manager:
            map_list = self.get_property(DreameMowerProperty.MAP_LIST)
            if map_list and map_list != "":
                try:
                    map_list = json.loads(map_list)
                    object_name = map_list.get("object_name")
                    if object_name is None:
                        object_name = map_list.get("obj_name")
                    if object_name and object_name != "":
                        _LOGGER.info("Property MAP_LIST Changed: %s", object_name)
                        self._map_manager.set_map_list_object_name(object_name, map_list.get("md5"))
                    else:
                        self._last_map_list_request = 0
                except:
                    pass

    def _recovery_map_list_changed(self, previous_recovery_map_list: Any = None) -> None:
        """Update recovery list object name on map manager recovery list property when changed"""
        if self._map_manager:
            map_list = self.get_property(DreameMowerProperty.RECOVERY_MAP_LIST)
            if map_list and map_list != "":
                try:
                    map_list = json.loads(map_list)
                    object_name = map_list.get("object_name")
                    if object_name is None:
                        object_name = map_list.get("obj_name")
                    if object_name and object_name != "":
                        self._map_manager.set_recovery_map_list_object_name(object_name)
                    else:
                        self._last_map_list_request = 0
                except:
                    pass

    def _map_recovery_status_changed(self, previous_map_recovery_status: Any = None) -> None:
        run_device_plan(self, self._map_recovery_status_changed_plan(previous_map_recovery_status))

    def _map_recovery_status_changed_plan(
        self, previous_map_recovery_status: Any = None,
    ) -> Generator[PropertyReadRequest | PropertyResponse, Any, None]:
        if previous_map_recovery_status and self.status.map_recovery_status:
            if self.status.map_recovery_status == DreameMapRecoveryStatus.SUCCESS.value:
                if not self._protocol.dreame_cloud:
                    self._last_map_list_request = 0
                if self._map_manager is not None:
                    self._map_manager.request_next_map()
                    self._map_manager.request_next_recovery_map_list()

            if self.status.map_recovery_status != DreameMapRecoveryStatus.RUNNING.value:
                yield from self._request_properties_plan([DreameMowerProperty.MAP_RECOVERY_STATUS])

    def _map_backup_status_changed(self, previous_map_backup_status: Any = None) -> None:
        run_device_plan(self, self._map_backup_status_changed_plan(previous_map_backup_status))

    def _map_backup_status_changed_plan(
        self, previous_map_backup_status: Any = None,
    ) -> Generator[PropertyReadRequest | PropertyResponse, Any, None]:
        if previous_map_backup_status and self.status.map_backup_status:
            if self.status.map_backup_status == DreameMapBackupStatus.SUCCESS.value:
                if not self._protocol.dreame_cloud:
                    self._last_map_list_request = 0
                if self._map_manager is not None:
                    self._map_manager.request_next_recovery_map_list()
            if self.status.map_backup_status != DreameMapBackupStatus.RUNNING.value:
                yield from self._request_properties_plan([DreameMowerProperty.MAP_BACKUP_STATUS])

    def _cleaning_mode_changed(self, previous_cleaning_mode: Any = None) -> None:
        run_device_plan(self, self._cleaning_mode_changed_plan(previous_cleaning_mode))

    def _cleaning_mode_changed_plan(
        self, previous_cleaning_mode: Any = None,
    ) -> Generator[PropertyRequest, Any, None]:
        value = self.get_property(DreameMowerProperty.CLEANING_MODE)
        new_cleaning_mode = (
            DreameMowerCleaningMode(value)
            if isinstance(value, int)
            and not isinstance(value, bool)
            and value in DreameMowerCleaningMode._value2member_map_
            else None
        )

        if previous_cleaning_mode is not None and self.status.go_to_zone:
            self.status.go_to_zone.cleaning_mode = None

        if self.status.cleaning_mode != new_cleaning_mode:
            self.status.cleaning_mode = new_cleaning_mode

            if self._ready and self.capability.cleaning_route:
                new_list = CLEANING_ROUTE_TO_NAME.copy()
                if (
                    self.status.cleaning_mode == DreameMowerCleaningMode.MOWING
                ):
                    new_list.pop(DreameMowerCleaningRoute.DEEP)
                    new_list.pop(DreameMowerCleaningRoute.INTENSIVE)
                self.status.cleaning_route_list = {v: k for k, v in new_list.items()}

                if (
                    new_cleaning_mode is DreameMowerCleaningMode.MOWING
                    and self.status.cleaning_route
                    in (
                        DreameMowerCleaningRoute.DEEP,
                        DreameMowerCleaningRoute.INTENSIVE,
                    )
                ):
                    yield from self._set_auto_switch_property_plan(
                        DreameMowerAutoSwitchProperty.CLEANING_ROUTE,
                        DreameMowerCleaningRoute.STANDARD.value,
                    )

    def _task_status_changed(self, previous_task_status: Any = None) -> None:
        """Apply task transitions and their ordered device follow-ups."""
        run_device_plan(self, self._task_status_changed_plan(previous_task_status))

    def _task_status_changed_plan(
        self, previous_task_status: Any = None,
    ) -> Generator[DevicePlanEffect, Any, None]:
        """Preserve task state changes across restoration and property reads."""
        if previous_task_status is not None:
            if previous_task_status in DreameMowerTaskStatus._value2member_map_:
                previous_task_status = DreameMowerTaskStatus(previous_task_status)

            task_status = self.get_property(DreameMowerProperty.TASK_STATUS)
            if task_status in DreameMowerTaskStatus._value2member_map_:
                task_status = DreameMowerTaskStatus(task_status)

            if previous_task_status is DreameMowerTaskStatus.COMPLETED:
                # as implemented on the app
                self._update_property(DreameMowerProperty.CLEANING_TIME, 0)
                self._update_property(DreameMowerProperty.CLEANED_AREA, 0)

            if self._map_manager is not None:
                # Update map data for renderer to update the map image according to the new task status
                if previous_task_status is DreameMowerTaskStatus.COMPLETED:
                    if (
                        task_status is DreameMowerTaskStatus.AUTO_CLEANING
                        or task_status is DreameMowerTaskStatus.ZONE_CLEANING
                        or task_status is DreameMowerTaskStatus.SEGMENT_CLEANING
                        or task_status is DreameMowerTaskStatus.SPOT_CLEANING
                        or task_status is DreameMowerTaskStatus.CRUISING_PATH
                        or task_status is DreameMowerTaskStatus.CRUISING_POINT
                    ):
                        # Clear path on current map on cleaning start as implemented on the app
                        self._map_manager.editor.clear_path()
                    elif task_status is DreameMowerTaskStatus.FAST_MAPPING:
                        # Clear current map on mapping start as implemented on the app
                        self._map_manager.editor.reset_map()
                    else:
                        self._map_manager.editor.refresh_map()
                else:
                    self._map_manager.editor.refresh_map()

            if task_status is DreameMowerTaskStatus.COMPLETED:
                if (
                    previous_task_status is DreameMowerTaskStatus.CRUISING_PATH
                    or previous_task_status is DreameMowerTaskStatus.CRUISING_POINT
                    or self.status.go_to_zone
                ):
                    if self._map_manager is not None:
                        # Get the new map list from cloud
                        self._map_manager.editor.set_cruise_points([])
                        self._map_manager.request_next_map_list()
                    self._cleaning_history_update = time.time()
                elif previous_task_status is DreameMowerTaskStatus.FAST_MAPPING:
                    # as implemented on the app
                    self._update_property(DreameMowerProperty.CLEANING_TIME, 0)
                    if self._map_manager is not None:
                        # Mapping is completed, get the new map list from cloud
                        self._map_manager.request_next_map_list()
                elif (
                    self.status.cleanup_started
                    and not self.status.cleanup_completed
                    and (self.status.status is DreameMowerStatus.BACK_HOME or not self.status.running)
                ):
                    self.status.cleanup_started = False
                    self.status.cleanup_completed = True
                    self._cleaning_history_update = time.time()
            else:
                self.status.cleanup_started = not (
                    self.status.fast_mapping
                    or self.status.cruising
                    or (
                        task_status is DreameMowerTaskStatus.DOCKING_PAUSED
                        and previous_task_status is DreameMowerTaskStatus.COMPLETED
                    )
                )
                self.status.cleanup_completed = False

            if self.status.go_to_zone is not None and not (
                task_status is DreameMowerTaskStatus.ZONE_CLEANING
                or task_status is DreameMowerTaskStatus.ZONE_CLEANING_PAUSED
                or task_status is DreameMowerTaskStatus.ZONE_DOCKING_PAUSED
                or task_status is DreameMowerTaskStatus.CRUISING_POINT
                or task_status is DreameMowerTaskStatus.CRUISING_POINT_PAUSED
            ):
                yield from self._restore_go_to_zone_plan()

            if self._map_manager:
                self._map_manager.editor.refresh_map()

            if (
                task_status is DreameMowerTaskStatus.COMPLETED
                or previous_task_status is DreameMowerTaskStatus.COMPLETED
            ):
                # Get properties that only changes when task status is changed
                properties = [
                    DreameMowerProperty.BLADES_TIME_LEFT,
                    DreameMowerProperty.BLADES_LEFT,
                    DreameMowerProperty.SIDE_BRUSH_TIME_LEFT,
                    DreameMowerProperty.SIDE_BRUSH_LEFT,
                    DreameMowerProperty.FILTER_LEFT,
                    DreameMowerProperty.FILTER_TIME_LEFT,
                    DreameMowerProperty.TANK_FILTER_LEFT,
                    DreameMowerProperty.TANK_FILTER_TIME_LEFT,
                    DreameMowerProperty.SILVER_ION_TIME_LEFT,
                    DreameMowerProperty.SILVER_ION_LEFT,
                    DreameMowerProperty.LENSBRUSH_TIME_LEFT,
                    DreameMowerProperty.LENSBRUSH_LEFT,
                    DreameMowerProperty.SQUEEGEE_TIME_LEFT,
                    DreameMowerProperty.SQUEEGEE_LEFT,
                    DreameMowerProperty.TOTAL_CLEANING_TIME,
                    DreameMowerProperty.CLEANING_COUNT,
                    DreameMowerProperty.TOTAL_CLEANED_AREA,
                    DreameMowerProperty.TOTAL_RUNTIME,
                    DreameMowerProperty.TOTAL_CRUISE_TIME,
                    DreameMowerProperty.FIRST_CLEANING_DATE,
                    DreameMowerProperty.SCHEDULE,
                    DreameMowerProperty.SCHEDULE_CANCEL_REASON,
                    DreameMowerProperty.CRUISE_SCHEDULE,
                ]

                if not self.capability.disable_sensor_cleaning:
                    properties.extend(
                        [
                            DreameMowerProperty.SENSOR_DIRTY_LEFT,
                            DreameMowerProperty.SENSOR_DIRTY_TIME_LEFT,
                        ]
                    )

                if self._map_manager is not None:
                    properties.extend(
                        [
                            DreameMowerProperty.MAP_LIST,
                            DreameMowerProperty.RECOVERY_MAP_LIST,
                        ]
                    )
                    self._last_map_list_request = time.time()

                try:
                    yield from self._request_properties_plan(properties)
                except Exception as ex:
                    pass

                if self._protocol.prefer_cloud and self._protocol.dreame_cloud:
                    self.schedule_update(1, True)

    def _status_changed(self, previous_status: Any = None) -> None:
        run_device_plan(self, self._status_changed_plan(previous_status))

    def _status_changed_plan(
        self, previous_status: Any = None,
    ) -> Generator[DevicePlanEffect, Any, None]:
        if previous_status is not None:
            if previous_status in DreameMowerStatus._value2member_map_:
                previous_status = DreameMowerStatus(previous_status)

            status = self.get_property(DreameMowerProperty.STATUS)
            if (
                self._remote_control
                and status != DreameMowerStatus.REMOTE_CONTROL.value
                and previous_status != DreameMowerStatus.REMOTE_CONTROL.value
            ):
                self._remote_control = False

            if (
                not self.capability.cruising
                and status == DreameMowerStatus.BACK_HOME
                and previous_status == DreameMowerStatus.ZONE_CLEANING
                and self.status.started
                and self.status.go_to_zone
            ):
                self.status.cleanup_started = False
                self.status.cleanup_completed = False
                self.status.go_to_zone.stop = True
                yield from self._restore_go_to_zone_plan(True)
            elif (
                not self.status.started
                and self.status.cleanup_started
                and not self.status.cleanup_completed
                and (self.status.status is DreameMowerStatus.BACK_HOME or not self.status.running)
            ):
                self.status.cleanup_started = False
                self.status.cleanup_completed = True
                self._cleaning_history_update = time.time()

                did = DreameMowerProperty.TASK_STATUS.value
                if did in self._property_update_callback:
                    yield from self._deliver_property_callbacks_plan([
                        (callback, self.status.task_status.value)
                        for callback in self._property_update_callback[did]
                    ])
                self._property_changed()
            elif status == DreameMowerStatus.CHARGING.value and previous_status == DreameMowerStatus.BACK_HOME.value:
                self._cleaning_history_update = time.time()

            if previous_status == DreameMowerStatus.OTA.value:
                self._ready = False
                yield DeviceReconnect()

            if self._map_manager:
                self._map_manager.editor.refresh_map()

    def _charging_status_changed(self, previous_charging_status: Any = None) -> None:
        self._remote_control = False
        if previous_charging_status is not None:
            if self._map_manager:
                self._map_manager.editor.refresh_map()

            if (
                self._protocol.dreame_cloud
                and self.status.charging_status != DreameMowerChargingStatus.CHARGING_COMPLETED
            ):
                self.schedule_update(2, True)

    def _ai_obstacle_detection_changed(self, previous_ai_obstacle_detection: Any = None) -> None:
        """AI Detection property returns multiple values as json or int this function parses and sets the sub properties to memory"""
        ai_value = self.get_property(DreameMowerProperty.AI_DETECTION)
        changed = False
        dirty_ai_data = self._dirty_ai_data or {}
        if isinstance(ai_value, str):
            settings = json.loads(ai_value)
            if settings and self.ai_data is None:
                self.ai_data = {}
            ai_data = self.ai_data if self.ai_data is not None else {}

            for prop in DreameMowerStrAIProperty:
                if prop.value in settings:
                    value = settings[prop.value]
                    if prop.name in dirty_ai_data:
                        updated_at = dirty_ai_data[prop.name].update_time
                        if (
                            dirty_ai_data[prop.name].value != value
                            and updated_at is not None
                            and time.time() - updated_at < self._discard_timeout
                        ):
                            _LOGGER.info(
                                "AI Property %s Value Discarded: %s <- %s",
                                prop.name,
                                dirty_ai_data[prop.name].value,
                                value,
                            )
                            continue
                        del dirty_ai_data[prop.name]

                    current_value = ai_data.get(prop.name)
                    if current_value != value:
                        if current_value is not None:
                            _LOGGER.info(
                                "AI Property %s Changed: %s -> %s",
                                prop.name,
                                current_value,
                                value,
                            )
                        else:
                            _LOGGER.info("AI Property %s Added: %s", prop.name, value)
                        changed = True
                        ai_data[prop.name] = value
        elif isinstance(ai_value, int):
            if self.ai_data is None:
                self.ai_data = {}

            for int_prop in DreameMowerAIProperty:
                bit = int(int_prop.value)
                value = (ai_value & bit) == bit
                if int_prop.name in dirty_ai_data:
                    updated_at = dirty_ai_data[int_prop.name].update_time
                    if (
                        dirty_ai_data[int_prop.name].value != value
                        and updated_at is not None
                        and time.time() - updated_at < self._discard_timeout
                    ):
                        _LOGGER.info(
                            "AI Property %s Value Discarded: %s <- %s",
                            int_prop.name,
                            dirty_ai_data[int_prop.name].value,
                            value,
                        )
                        continue
                    del dirty_ai_data[int_prop.name]

                current_value = self.ai_data.get(int_prop.name)
                if current_value != value:
                    if current_value is not None:
                        _LOGGER.info(
                            "AI Property %s Changed: %s -> %s",
                            int_prop.name,
                            current_value,
                            value,
                        )
                    else:
                        _LOGGER.info("AI Property %s Added: %s", int_prop.name, value)
                    changed = True
                    self.ai_data[int_prop.name] = value

        if changed:
            self._last_change = time.time()
            if self._ready:
                self._property_changed()

        # Device feature state is not evidence of cloud privacy-policy consent.
        # Only a validated cloud acceptance response updates that status.

    def _auto_switch_settings_changed(self, previous_auto_switch_settings: Any = None) -> None:
        value = self.get_property(DreameMowerProperty.AUTO_SWITCH_SETTINGS)
        if isinstance(value, str) and len(value) > 2:
            cleangenius_changed = False
            try:
                settings = json.loads(value)
                settings_dict = {}

                if isinstance(settings, list):
                    for setting in settings:
                        settings_dict[setting["k"]] = setting["v"]
                elif "k" in settings:
                    settings_dict[settings["k"]] = settings["v"]

                if settings_dict and self.auto_switch_data is None:
                    self.auto_switch_data = {}
                auto_switch_data = self.auto_switch_data if self.auto_switch_data is not None else {}

                changed = False
                for prop in DreameMowerAutoSwitchProperty:
                    if prop.value in settings_dict:
                        value = settings_dict[prop.value]

                        if prop.name in self._dirty_auto_switch_data:
                            updated_at = self._dirty_auto_switch_data[prop.name].update_time
                            if (
                                self._dirty_auto_switch_data[prop.name].value != value
                                and updated_at is not None
                                and time.time() - updated_at < self._discard_timeout
                            ):
                                _LOGGER.info(
                                    "Property %s Value Discarded: %s <- %s",
                                    prop.name,
                                    self._dirty_auto_switch_data[prop.name].value,
                                    value,
                                )
                                continue
                            del self._dirty_auto_switch_data[prop.name]

                        current_value = auto_switch_data.get(prop.name)
                        if current_value != value:
                            if prop == DreameMowerAutoSwitchProperty.CLEANGENIUS:
                                cleangenius_changed = True

                            if current_value is not None:
                                _LOGGER.info(
                                    "Property %s Changed: %s -> %s",
                                    prop.name,
                                    current_value,
                                    value,
                                )
                            else:
                                _LOGGER.info("Property %s Added: %s", prop.name, value)
                            changed = True
                            auto_switch_data[prop.name] = value

                if changed:
                    self._last_change = time.time()
                    if self._ready and previous_auto_switch_settings is not None:
                        self._property_changed()
            except Exception as ex:
                _LOGGER.error("Failed to parse auto switch settings: %s", ex)

            if cleangenius_changed and self._map_manager and self._ready and previous_auto_switch_settings is not None:
                self._map_manager.editor.refresh_map()

    def _dnd_task_changed(self, previous_dnd_task: Any = None) -> None:
        dnd_tasks = self.get_property(DreameMowerProperty.DND_TASK)
        if dnd_tasks and dnd_tasks != "":
            self.status.dnd_tasks = json.loads(dnd_tasks)

    def _stream_status_changed(self, previous_stream_status: Any = None) -> None:
        stream_status = self.get_property(DreameMowerProperty.STREAM_STATUS)
        if stream_status and stream_status != "" and stream_status != "null":
            stream_status = json.loads(stream_status)
            if stream_status and stream_status.get("result") == 0:
                self.status.stream_session = stream_status.get("session")
                operation_type = stream_status.get("operType")
                operation = stream_status.get("operation")
                if operation_type:
                    if operation_type == "end" or operation == "end":
                        self.status.stream_status = DreameMowerStreamStatus.IDLE
                    elif operation_type == "start" or operation == "start":
                        if operation:
                            if operation == "monitor" or operation_type == "monitor":
                                self.status.stream_status = DreameMowerStreamStatus.VIDEO
                            elif operation == "intercom" or operation_type == "intercom":
                                self.status.stream_status = DreameMowerStreamStatus.AUDIO
                            elif operation == "recordVideo" or operation_type == "recordVideo":
                                self.status.stream_status = DreameMowerStreamStatus.RECORDING

    def _shortcuts_changed(self, previous_shortcuts: Any = None) -> None:
        shortcuts = self.get_property(DreameMowerProperty.SHORTCUTS)
        if shortcuts and shortcuts != "":
            shortcuts = json.loads(shortcuts)
            if shortcuts:
                # response = self.call_shortcut_action("GET_COMMANDS")
                new_shortcuts = {}
                for shortcut in shortcuts:
                    id = shortcut["id"]
                    running = (
                        False
                        if "state" not in shortcut
                        else bool(shortcut["state"] == "0" or shortcut["state"] == "1")
                    )
                    name = base64.decodebytes(shortcut["name"].encode("utf8")).decode("utf-8")
                    tasks = None
                    # response = self.call_shortcut_action("GET_COMMAND_BY_ID", {"id": id})
                    # if response and "out" in response:
                    #    data = response["out"]
                    #    if data and len(data):
                    #        if "value" in data[0] and data[0]["value"] != "":
                    #            tasks = []
                    #            for task in json.loads(data[0]["value"]):
                    #                segments = []
                    #                for segment in task:
                    #                    segments.append(ShortcutTask(segment_id=segment[0], suction_level=segment[1], water_volume=segment[2], cleaning_times=segment[3], cleaning_mode=segment[4]))
                    #                tasks.append(segments)
                    new_shortcuts[id] = Shortcut(id=id, name=name, running=running, tasks=tasks)
                self.status.shortcuts = new_shortcuts

    def _voice_assistant_language_changed(self, previous_voice_assistant_language: Any = None) -> None:
        value = self.get_property(DreameMowerProperty.VOICE_ASSISTANT_LANGUAGE)
        language_list = self.status.voice_assistant_language_list
        if value and len(value):
            language_names = VOICE_ASSISTANT_LANGUAGE_TO_NAME.copy()
            language_names.pop(DreameMowerVoiceAssistantLanguage.DEFAULT)
            language_list = {v: k for k, v in language_names.items()}
        elif DreameMowerVoiceAssistantLanguage.DEFAULT.value not in language_list:
            language_list = {v: k for k, v in VOICE_ASSISTANT_LANGUAGE_TO_NAME.items()}
        self.status.voice_assistant_language_list = language_list

    def _off_peak_charging_changed(self, previous_off_peak_charging: Any = None) -> None:
        off_peak_charging = self.get_property(DreameMowerProperty.OFF_PEAK_CHARGING)
        if off_peak_charging and off_peak_charging != "":
            self.status.off_peak_charging_config = json.loads(off_peak_charging)

    def _error_changed(self, previous_error: Any = None) -> None:
        from .device_action_plan import run_device_plan

        run_device_plan(self, self._error_changed_plan(previous_error))

    def _error_changed_plan(
        self, previous_error: Any = None,
    ) -> Generator[ActionDelay | ActionRequest | PropertyRequest, Any, None]:
        """Restore interrupted navigation before refreshing the displayed map."""
        if previous_error is not None and self.status.go_to_zone and self.status.has_error:
            yield from self._restore_go_to_zone_plan(True)

        if self._map_manager and previous_error is not None:
            self._map_manager.editor.refresh_map()

    def _battery_level_changed(self, previous_battery_level: Any = None) -> None:
        if self._map_manager and previous_battery_level is not None and self.status.battery_level == 100:
            self._map_manager.editor.refresh_map()

    def _property_changed(self) -> None:
        """Call external listener when a property changed"""
        if self._update_callback:
            self._update_callback()

    def _map_changed(self) -> None:
        from .device_action_plan import run_device_plan

        run_device_plan(self, self._map_changed_plan())

    def _map_changed_plan(
        self,
    ) -> Generator[ActionDelay | ActionRequest | PropertyRequest, Any, None]:
        """Keep map notification state ordered around restoration commands."""
        map_data = self.status.current_map
        map_manager = self._map_manager
        if self._map_select_time:
            self._map_select_time = None
        if map_data and self.status.started:
            if (
                self.status.go_to_zone is None
                and not self.status._capability.cruising
                and self.status.zone_cleaning
                and map_data.dimensions is not None
                and map_manager is not None
            ):
                if map_data.active_areas and len(map_data.active_areas) == 1:
                    area = map_data.active_areas[0]
                    size = map_data.dimensions.grid_size
                    if area.check_size(size):
                        new_cleaning_mode = DreameMowerCleaningMode.MOWING.value

                        size = int(map_data.dimensions.grid_size / 2)
                        self.status.go_to_zone = GoToZoneSettings(
                            x=area.x0 + size,
                            y=area.y0 + size,
                            stop=bool(not map_manager.ready),
                            size=size,
                            cleaning_mode=new_cleaning_mode,
                        )
                        map_manager.editor.set_active_areas([])
                    else:
                        self.status.go_to_zone = False
                else:
                    self.status.go_to_zone = False

            if self.status.go_to_zone:
                position = map_data.robot_position
                if position:
                    size = self.status.go_to_zone.size
                    x = self.status.go_to_zone.x
                    y = self.status.go_to_zone.y
                    if x is not None and y is not None and (
                        position.x >= x - size
                        and position.x <= x + size
                        and position.y >= y - size
                        and position.y <= y + size
                    ):
                        yield from self._restore_go_to_zone_plan(True)

            if self.status.docked != map_data.docked and self._protocol.prefer_cloud:
                self.schedule_update(self._update_interval, True)

        if map_manager is not None and map_manager.ready:
            self._property_changed()

    def _update_failed(self, ex: Exception) -> None:
        """Call external listener when update failed"""
        if self._error_callback:
            self._error_callback(ex)

    def _action_update_task(self) -> None:
        self._update_task(True)

    def _update_task(
        self, force_request_properties: bool = False, *, _timer: Timer | None = None,
    ) -> None:
        """Timer task for updating properties periodically"""
        with self._update_timer_lock:
            if _timer is not None:
                if self._update_timer is not _timer:
                    return
            elif self._update_timer is not None:
                self._update_timer.cancel()
            self._update_timer = None
            if self.disconnected:
                return
        if self._native_update_scheduler is not None:
            self._native_update_scheduler(self, 0, force_request_properties)
            return
        try:
            self.update(force_request_properties)
        except Exception as error:
            self._complete_scheduled_update(error)
        else:
            self._complete_scheduled_update(None)

    def _complete_scheduled_update(self, error: Exception | None) -> None:
        """Apply the same availability and rescheduling policy for both transports."""
        if error is None:
            if self._ready:
                self.available = True
            self._update_fail_count = 0
        else:
            ex = error
            self._update_fail_count = self._update_fail_count + 1
            if self.available:
                self._last_update_failed = time.time()
                if self._update_fail_count <= 3:
                    _LOGGER.debug(
                        "Update failed, retrying %s: %s",
                        self._update_fail_count,
                        str(ex),
                    )
                elif self._ready:
                    _LOGGER.warning("Update Failed: %s", str(ex))
                    self.available = False
                    self._update_failed(ex)

        if not self.disconnected:
            self.schedule_update(self._update_interval)
