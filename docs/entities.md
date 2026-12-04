# Entities

[Back to the README](../README.md) · [Configuration](configuration.md)

The primary entity is:

- `lawn_mower.<device>`

Its `feature_capabilities` attribute exposes stable optional-feature support as
`supported`, `unsupported`, or `unknown`, together with the evidence source.
Only confirmed model facts are listed explicitly; unlisted models and features
remain unknown so runtime discovery can continue. The live-video camera is not
created for a model known not to support it, while unknown models retain normal
capability detection.

Common user-facing helpers include:

- `sensor.<device>_activity`
- `sensor.<device>_state_name`
- `sensor.<device>_error`
- `sensor.<device>_last_mower_error`
- `sensor.<device>_last_mower_notification`
- `sensor.<device>_battery`
- `sensor.<device>_mowing_progress`
- `sensor.<device>_observed_mowing_time`
- `sensor.<device>_last_observed_run_duration`
- `sensor.<device>_selected_mowing_action`
- `sensor.<device>_selected_map`
- `sensor.<device>_selected_target`
- `sensor.<device>_selected_zone_mowing_height`
- `sensor.<device>_selected_zone_efficiency_mode`
- `sensor.<device>_selected_zone_direction_mode`
- `sensor.<device>_selected_zone_obstacle_avoidance`
- `sensor.<device>_selected_zone_obstacle_distance`
- `sensor.<device>_selected_zone_obstacle_height`
- `sensor.<device>_selected_zone_obstacle_classes`
- `sensor.<device>_runtime_mission_progress`
- `sensor.<device>_runtime_current_area`
- `sensor.<device>_runtime_total_area`
- `sensor.<device>_runtime_live_track_length`
- `sensor.<device>_runtime_live_track_point_count`
- `sensor.<device>_weather_protection_status`
- `select.<device>_map`
- `select.<device>_mowing_action`
- `select.<device>_edge`
- `select.<device>_zone`
- `select.<device>_spot`
- `select.<device>_rain_delay`
- `switch.<device>_charging_period`
- `switch.<device>_rain_protection`
- `time.<device>_charging_period_start`
- `time.<device>_charging_period_end`
- `sensor.<device>_resume_battery_level` (app setting: resume an interrupted task at this level; attribute `resume_after_charging`)
- `sensor.<device>_recharge_battery_level` (app setting: return to the station at this level)
- `binary_sensor.<device>_docked`
- `binary_sensor.<device>_charging`
- `binary_sensor.<device>_bluetooth_connected`
- `binary_sensor.<device>_mowing`
- `binary_sensor.<device>_task_active`
- `binary_sensor.<device>_task_resumable`
- `binary_sensor.<device>_rain_delay_active`
- `binary_sensor.<device>_returning`
- `button.<device>_end_current_task`
- `button.<device>_dock_without_ending_session`
- `calendar.<device>_schedule`
- `event.<device>_person_detection` on the MOVA LiDAX Ultra 800 and Dreame A3 AWD 1000
- `camera.<device>_live_video` on supported Linux hosts

**Error** shows the mower's current fault. **Last Mower Error** retains the
latest fault message, code, source, and observation time after the fault clears.
**Last Mower Notification** retains the latest fault or actionable warning and
lists up to five recent conditions in its `recent` attribute, newest first.
These sensors work even when optional persistent notifications are off and remain
readable while the mower is offline. The bounded list and last error survive an
integration reload or Home Assistant restart for up to 30 days. A restored
condition has unknown current status until a fresh snapshot confirms that it is
active or cleared. This history records observations made by the integration;
it is not a complete device notification log.

**Person detection** publishes each fresh `human_detected` realtime announcement,
even when the mower's current warning remains unchanged. Code `27` is a notice
while these confirmed models keep mowing, and remains a fault when they halt.
See [person detection automations](notifications.md#person-detection-events) for
an example and the event's delivery limits.

**End Current Task** ends a resumable mowing task without sending the mower to
the dock. **Dock Without Ending Session** sends it to the dock while keeping
the task resumable. Use the mower's normal dock action to end the task and
return to the dock. The end-task button uses the same confirmed operation as
the `cancel_current_task` action; it waits for the mower's inactive state before
reporting success.

For the MOVA LiDAX Ultra 800, a confirmed idle-in-station message can cover gaps
of up to 365 seconds while the mower remains docked and charging. Repeated
charging messages leave that deadline in place. A subsequent state change can
invalidate the earlier idle confirmation. A regular refresh can also read the
mower's state and task frame together. When both confirm standby, the task
status source is `heartbeat_docked_property_read`.

For automations that require a confirmed inactive session, check that the lawn
mower entity is available and that its `mowing_session_active` attribute is
explicitly `false`. A missing value or unavailable Task Resumable sensor means
task telemetry is unresolved. A docked mower can still have a resumable task.

**Find My Mower** makes the mower play its locator sound, like the app's
Find my mower control. It does not move the mower or change its task.

## Schedule plan switches

Each mower-native schedule plan switch exposes `schedule_control: true`,
`map_index`, `map_label`, `plan_id`, `name`, `enabled`, and `version`.
Its `tasks` attribute preserves the weekday and start time for every decoded
task, including multiple tasks on the same day:

```yaml
tasks:
  - weekday: mon
    start_time: "08:00"
    end_time: "09:00"
  - weekday: mon
    start_time: "12:30"
    end_time: "13:30"
  - weekday: wed
    start_time: "17:00"
    task_id: 7
```

`weekday` uses `sun`, `mon`, `tue`, `wed`, `thu`, `fri`, or `sat`.
Times use the mower's local weekly schedule in `HH:MM` format. `end_time` is
included only when reported; start-only schedules do not have an inferred end.
`task_id` is included only when supplied by the schedule protocol. Tasks retain
the decoded day/task order. Disabled plans keep their tasks so cards can show
their configured schedule without treating it as active. Empty plans expose
`tasks: []`; unused, unnamed, disabled plan slots still have no switch.

The existing `weekdays`, `start_times`, and `task_count` attributes retain their
values and ordering for compatibility. `weekdays` lists days containing tasks,
while `start_times` lists task starts across the whole plan; those lists do not
encode a day/time pairing. Cards should use `tasks` for exact per-day times and
can fall back to the older summaries when `tasks` is absent.

## Mowing time

**Current Mowing Time** is reported by the mower. It remains unavailable when
the firmware supplies no duration; a completed work-log total is not a current
session measurement.

**Observed Mowing Time** is a separate, integration-measured duration in minutes.
It accumulates between successful observations of the mowing state, excludes
observed pauses and docking, and freezes across connection failures. It is a
sampled state duration, not a measurement of blade activity. A new confirmed
session resets it; before mowing is observed it has no value.

Its `partial` attribute is true if observation began mid-session or a connection
gap left time unobserved. After a restart, saved time continues only when fresh
telemetry identifies the same firmware task within 24 hours. Time while Home
Assistant was offline is excluded, and the restored measurement is partial.
If task identity is missing or changed, the saved observation becomes an
interrupted previous-run summary instead of being added to a new session.
The mower entity also exposes `observed_mowing_time` and
`observed_mowing_time_details` attributes for consumers that do not use the sensor.

**Last Observed Run Duration** retains the previous observation after a session
ends or is replaced. Its `measurement_state` distinguishes an observed ending
from an interruption; neither is proof that the mower completed its target area.
Saved summaries older than 30 days are not restored.

### Restart storage

The integration overwrites one private checkpoint per mower, limited to 16 KiB
including storage metadata. It contains only the current observation, one
previous-run summary, minimal retained position/map identity evidence, five
recent conditions, the last error, and five scheduled-start outcomes. It
does not contain routes, point clouds, images, credentials, or raw telemetry.

Progress is checkpointed on a 60-second schedule while observations change.
State transitions are coalesced and rate-limited, and orderly shutdown or reload
flushes the latest observation. A sudden crash can lose progress since the last
checkpoint; it cannot make offline time count as mowing. Atomic replacement
protects the previous file if a write fails. Removing the integration entry
removes its checkpoint. Corrupt or incompatible saved data does not block normal
mower operation.

The changing observation timestamp is excluded from Recorder history, while
the numeric duration remains available for normal HA history. This checkpoint
limit is separate from Recorder retention and the optional saved map preview.

## Zone mowing history

**Least Recently Mowed Zone** identifies the active map's zone with the oldest
known completed whole-zone mowing. A newer interrupted run does not replace its
last completion. Edge-only, spot and patrol tasks do not count as whole-zone
completion.

The integration reads at most 30 recent session summaries. A summary is attributed
only when its explicit map hash matches the current, uniquely identified,
hash-verified map revision. Changing or editing a map can therefore make old
history unknown. Zone numbers alone never establish map identity.

Hydration reads up to five new summaries per pass, preserving successful reads
when another download fails. Partial history is eligible for retry after 30
seconds; complete history refreshes every five minutes. This optional work runs
separately after schedule and other metadata refreshes, and remains owned by the
coordinator for shutdown.

The sensor is unavailable while history is incomplete or unattributed, or when
no active zone has a known completion on the current map revision. A zone without
a known completion on that revision is prioritized before zones with known
dates and is listed in `unknown_zone_ids`. This keeps missing history from
permanently excluding that zone from a rotation; it does not establish its
actual last mowing date or mean it has never been mowed. Requiring a date for
every active zone can keep the sensor unavailable after a map revision changes.
The attributes retain the known
per-zone dates and expose `history_complete`, `history_attributable`,
`observed_sessions` and `unknown_zone_ids`, alongside `zone_id`,
`last_completed_at` and the ordered `zones` list. Invalid timestamps cannot claim
completion or prevent sensor updates.

## Maintenance by model

Maintenance sensors keep the mower's positional CMS counters. Recognized
A3/A3 Pro variants use a 50-hour robot-maintenance interval and omit the
cleaning-brush entity. The two-eye `g2420`/`g2566` profiles also omit that entity
while retaining the 60-hour interval. Other existing families retain their
existing maintenance selection and 60-hour interval.
Negative counters are unavailable.

A3 (`q2501`) variants also have an optional **Edge Trimmer Remaining** sensor
and a disabled-by-default reset button. They require both a non-negative counter
and fresh, validated preference evidence of an installed attachment. If that
read fails, ordinary maintenance remains available. Counter resets preserve
the other slots and require the existing explicit write confirmation when
called through the service.

**Last Mower Error** and **Last Mower Notification** include recovery checks and
any known ambiguity in the code's firmware-dependent meaning while that exact
condition is active. These attributes describe the current confirmed condition;
they do not reclassify cleared history or clear faults.

## Optional diagnostics

Many reverse-engineering and validation helpers are disabled by default. Enable
them from the entity registry only when troubleshooting:

- live-path and all-map cameras
- map diagnostics camera
- runtime pose / heading / segment-count sensors
- all-schedules calendar
- rain delay end time sensor
- last schedule probe/write sensors
- last task-status, weather, and preference probe sensors
- raw vendor flag sensors
- manual-drive safety diagnostics
