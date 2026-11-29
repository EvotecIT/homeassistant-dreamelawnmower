"""Current-session trails survive verification gaps without borrowing new scope."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.app_protocol import (
    decode_mower_status_blob,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.map_visuals import (
    map_render_style,
)
from custom_components.dreame_lawn_mower.dreame_lawn_mower_client.mowing_map import (
    MAX_TRAIL_POINTS,
    MAX_TRAIL_SEGMENTS,
)

from .test_app_action_live_map import (
    a1_pro_packet,
    native_maps,
    publish,
    tracked_client,
)
from .test_runtime_map_identity import _coordinator


def _scene(client):
    return client._sync_get_mowing_map_scene(
        map_index=0, style=map_render_style(), label_scale=1,
    )


def _expire(client):
    client.runtime_map_identity_expires_at = datetime.now(UTC) - timedelta(seconds=1)


def _renew(client, index=0):
    client.update_runtime_map_identity(
        index, expires_at=datetime.now(UTC) + timedelta(seconds=60),
    )


def _next_packet(client, **changes):
    return publish(client, hex="next-verified", candidate_runtime_track_segments=(
        ((200, 100), (300, 100)),
    ), **changes)


@pytest.mark.parametrize("gap", ["expiry", "revocation", "unscoped"])
@pytest.mark.parametrize("reader", ["camera", "cached_scene"])
def test_same_session_resumes_its_trail_after_map_verification_gap(gap, reader):
    client = tracked_client()
    scene = _scene(client)
    assert len(client.mowing_map_runtime_overlay(scene)["trail"][0]) == 3
    if gap == "expiry":
        _expire(client)
    elif gap == "revocation":
        client.runtime_map_identity_expires_at = None
    else:
        client.update_runtime_live_tracking(None, active=True, map_index=None)
    hidden = client.mowing_map_runtime_overlay(scene)
    assert hidden["position_status"] == "last_known"
    assert hidden["trail"] == []
    _renew(client)
    assert client.mowing_map_runtime_overlay(scene)["position_status"] == "last_known"
    _next_packet(client)
    if reader == "camera":
        details = client._sync_get_vector_map_details()
        assert details["position_status"] == "current"
        assert details["runtime_track_point_count"] == 5
    else:
        overlay = client.mowing_map_runtime_overlay(scene)
        assert overlay["position_status"] == "current"
        assert sum(map(len, overlay["trail"])) == 5


def test_isolated_runtime_points_cannot_evict_drawable_session_trail():
    client = tracked_client()
    scene = _scene(client)
    # This is the shape in the reporter's fresh packet: two separate points,
    # neither a drawable line. Do not join across their explicit trace break.
    for index in range(40):
        publish(client, hex=f"isolated-{index}", candidate_runtime_track_segments=(
            ((150, 100),), ((170, 100),),
        ))
    details = client._sync_get_vector_map_details()
    assert details["runtime_track_point_count"] == 3
    overlay = client.mowing_map_runtime_overlay(scene)
    assert len(overlay["trail"]) == 1
    assert len(overlay["trail"][0]) == 3


@pytest.mark.parametrize("boundary", [
    "map", "task", "geometry", "inactive", "recovery_timeout",
])
def test_recovery_never_attaches_prior_trail_to_a_different_context(boundary):
    client = tracked_client()
    scene = _scene(client)
    _expire(client)
    if boundary == "map":
        _renew(client, 1)
    elif boundary == "inactive":
        client.update_runtime_live_tracking(None, active=False)
    elif boundary == "geometry":
        maps = native_maps()
        maps["maps"][0]["payload"]["map"][0]["data"][1][0] += 10
        client._sync_get_app_maps = lambda **kwargs: maps
        # The new geometry must be observed after identity renewal below.
    _renew(client)
    if boundary == "geometry":
        scene = _scene(client)
    if boundary == "recovery_timeout":
        # A long outage does not keep extending a recovery window on each read.
        owner = import_module(client.update_runtime_live_tracking.__module__)
        with patch.object(owner, "datetime") as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(seconds=91)
            client.update_runtime_map_identity(
                0, expires_at=clock.now.return_value + timedelta(seconds=60),
            )
            _next_packet(client)
    else:
        _next_packet(client, **(
            {"candidate_runtime_task_id": 101} if boundary == "task" else {}
        ))
    overlay = client.mowing_map_runtime_overlay(scene)
    assert sum(map(len, overlay["trail"])) == 2


def test_cached_unscoped_packet_does_not_restore_a_suspended_trail():
    client = tracked_client()
    scene = _scene(client)
    _expire(client)
    packet = _next_packet(client)
    _renew(client)
    client.update_runtime_live_tracking(packet, active=True, map_index=0)
    overlay = client.mowing_map_runtime_overlay(scene)
    assert overlay["position_status"] == "last_known"
    assert overlay["trail"] == []
    publish(client, hex="fresh-after-unscoped", candidate_runtime_track_segments=(
        ((300, 100), (400, 100)),
    ))
    assert sum(map(len, client.mowing_map_runtime_overlay(scene)["trail"])) == 5


def test_rejected_cached_packet_cannot_bypass_trail_recovery_timeout():
    client = tracked_client()
    scene = _scene(client)
    _expire(client)
    packet = _next_packet(client)
    _renew(client)
    client.update_runtime_live_tracking(packet, active=True, map_index=0)
    assert client.mowing_map_runtime_overlay(scene)["trail"] == []
    client.update_runtime_map_identity(
        0, expires_at=datetime.now(UTC) + timedelta(seconds=180),
    )
    # Replaying an event consumed without a verified map cannot count as fresh
    # scoped evidence, even if genuinely new telemetry arrives much later.
    owner = import_module(client.update_runtime_live_tracking.__module__)
    with patch.object(owner, "datetime") as clock:
        clock.now.return_value = datetime.now(UTC) + timedelta(seconds=91)
        publish(client, hex="fresh-after-long-gap", candidate_runtime_track_segments=(
            ((300, 100), (400, 100)),
        ))
    assert sum(map(len, client.mowing_map_runtime_overlay(scene)["trail"])) == 2


@pytest.mark.parametrize("packet", [
    "older_same_task", "older_other_task", "future_other_task",
])
def test_rejected_telemetry_cannot_replace_or_enter_recoverable_history(packet):
    """Delayed or future packets cannot erase or contaminate accepted trails."""
    client = tracked_client()
    scene = _scene(client)
    original = client.mowing_map_runtime_overlay(scene)
    before = client._sync_refresh_vector_map_view(current_map_index=0)
    observed = datetime.fromisoformat(original["position_observed_at"])
    publish(
        client,
        at=observed + timedelta(seconds=60 if packet.startswith("future") else -1),
        hex="rejected-different-content",
        candidate_runtime_task_id=100 if packet == "older_same_task" else 101,
        candidate_runtime_track_segments=(((300, 100), (400, 100)),),
    )
    after = client.mowing_map_runtime_overlay(scene)
    assert after["trail"] == original["trail"]
    assert after["position_observed_at"] == original["position_observed_at"]
    after_view = client._sync_refresh_vector_map_view(current_map_index=0)
    assert after_view.image_png == before.image_png
    _expire(client)
    _renew(client)
    _next_packet(client)
    assert sum(map(len, client.mowing_map_runtime_overlay(scene)["trail"])) == 5


@pytest.mark.parametrize("reader", ["renewal", "coordinator"])
def test_lazy_expiry_does_not_restart_an_already_elapsed_recovery_window(reader):
    client = tracked_client()
    scene = _scene(client)
    client._runtime_map_identity_expires_at = datetime.now(UTC) - timedelta(seconds=120)
    if reader == "coordinator":
        host = _coordinator()
        host.client = client
        host._runtime_map_identity_verified = True
        host._runtime_map_index_refreshed_at = (
            datetime.now(UTC) - timedelta(seconds=180)
        )
        host._expire_runtime_map_identity()
    _renew(client)
    _next_packet(client)
    assert sum(map(len, client.mowing_map_runtime_overlay(scene)["trail"])) == 2


def test_stale_first_packet_cannot_seed_recoverable_live_history():
    """A cached startup pose cannot become a trail in a later live session."""
    client = tracked_client(at=datetime.now(UTC) - timedelta(seconds=120))
    scene = _scene(client)
    assert client.mowing_map_runtime_overlay(scene)["trail"] == []
    _expire(client)
    _renew(client)
    _next_packet(client)
    assert sum(map(len, client.mowing_map_runtime_overlay(scene)["trail"])) == 2


@pytest.mark.parametrize("packet", ["short13", "short22", "invalid", "missing"])
def test_incomplete_task_evidence_waits_for_fresh_same_task_confirmation(packet):
    client = tracked_client()
    scene = _scene(client)
    original_trail = client.mowing_map_runtime_overlay(scene)["trail"]
    _expire(client)
    _renew(client)
    raw = [0xCE] + [0] * (20 if packet == "short22" else 11) + [0xCE]
    if packet == "invalid":
        raw[-1] = 0
    blob = replace(
        decode_mower_status_blob(raw), received_at=datetime.now(UTC).isoformat(),
    )
    if packet == "missing":
        blob = None
    client.update_runtime_live_tracking(blob, active=True, map_index=0)
    # A normal camera observation must not treat missing task evidence as a
    # different task, whether a short pose, malformed frame or absent callback.
    client._sync_get_vector_map_details()
    _next_packet(client)
    recovered = client.mowing_map_runtime_overlay(scene)["trail"]
    assert recovered[:len(original_trail)] == original_trail
    assert len(recovered[-1]) == 2


def test_fresh_unchanged_packet_recovers_cached_scene_without_duplicate_points():
    client = tracked_client()
    scene = _scene(client)
    _expire(client)
    _renew(client)
    client.update_runtime_live_tracking(
        replace(a1_pro_packet(), received_at=datetime.now(UTC).isoformat()),
        active=True, map_index=0,
    )
    overlay = client.mowing_map_runtime_overlay(scene)
    assert overlay["position_status"] == "current"
    assert sum(map(len, overlay["trail"])) == 3


def test_native_camera_and_scene_share_recovered_session_trail(monkeypatch):
    client = tracked_client()
    _scene(client)
    _expire(client)
    _renew(client)
    _next_packet(client)

    async def batch(*args):
        return {}

    async def app_maps(**kwargs):
        return native_maps()

    async def cloud_read(read):
        return await read(SimpleNamespace(async_get_batch_device_datas=batch))

    async def state_read(_client, read, **kwargs):
        return await asyncio.to_thread(read, None)

    client._async_cloud_read = cloud_read
    client.async_get_app_maps = app_maps
    owner = import_module(
        f"{client.async_refresh_vector_map_view.__module__.rsplit('.', 1)[0]}"
        ".client_vector_reads"
    )
    monkeypatch.setattr(owner, "async_read_device_state", state_read)

    async def read():
        view = await client.async_refresh_vector_map_view(current_map_index=0)
        scene = await client.async_get_mowing_map_scene(
            map_index=0, style=map_render_style(), label_scale=1,
        )
        assert view.details["runtime_track_point_count"] == 5
        assert sum(map(len, client.mowing_map_runtime_overlay(scene)["trail"])) == 5

    asyncio.run(read())


def _label_mission(client, generation):
    """Fresh telemetry of the current mission, adding no trail of its own."""
    blob = replace(
        a1_pro_packet(), received_at=datetime.now(UTC).isoformat(),
        hex=f"mission-{generation}", candidate_runtime_track_segments=(),
    )
    client.update_runtime_live_tracking(
        blob, active=True, map_index=0, mission_generation=generation,
    )


def _dock_an_hour_ago(client):
    """A charging pause: the mower docked an hour ago, its mission still open."""
    owner = import_module(client.update_runtime_live_tracking.__module__)
    with patch.object(owner, "datetime") as clock:
        clock.now.return_value = datetime.now(UTC) - timedelta(hours=1)
        client.update_runtime_live_tracking(None, active=False)


def _resume(client, generation, **changes):
    _renew(client)
    blob = replace(
        a1_pro_packet(), received_at=datetime.now(UTC).isoformat(), hex="after-dock",
        candidate_runtime_track_segments=(((200, 100), (300, 100)),), **changes,
    )
    client.update_runtime_live_tracking(
        blob, active=True, map_index=0, mission_generation=generation,
    )


@pytest.mark.parametrize("reader", ["camera", "cached_scene"])
def test_same_mission_trail_survives_a_long_recharge(reader):
    client = tracked_client()
    _label_mission(client, 7)
    scene = _scene(client)
    assert sum(map(len, client.mowing_map_runtime_overlay(scene)["trail"])) == 3
    _dock_an_hour_ago(client)
    assert client.mowing_map_runtime_overlay(scene)["trail"] == []
    _resume(client, 7)
    if reader == "camera":
        details = client._sync_get_vector_map_details()
        assert details["runtime_track_point_count"] == 5
    else:
        overlay = client.mowing_map_runtime_overlay(scene)
        assert sum(map(len, overlay["trail"])) == 5


@pytest.mark.parametrize("boundary", [
    "new_mission", "new_task", "unlabelled", "too_old",
])
def test_recharge_never_attaches_a_trail_to_another_mission(boundary):
    client = tracked_client()
    if boundary != "unlabelled":
        _label_mission(client, 7)
    scene = _scene(client)
    if boundary == "too_old":
        owner = import_module(client.update_runtime_live_tracking.__module__)
        with patch.object(owner, "datetime") as clock:
            clock.now.return_value = datetime.now(UTC) - timedelta(hours=25)
            client.update_runtime_live_tracking(None, active=False)
    else:
        _dock_an_hour_ago(client)
    _resume(
        client, 8 if boundary == "new_mission" else 7,
        **({"candidate_runtime_task_id": 101} if boundary == "new_task" else {}),
    )
    overlay = client.mowing_map_runtime_overlay(scene)
    assert sum(map(len, overlay["trail"])) == 2


def test_trail_budget_counts_points_not_packets():
    client = tracked_client()
    scene = _scene(client)
    for index in range(200):
        publish(client, hex=f"segment-{index}", candidate_runtime_track_segments=(
            ((100 + index, 100), (101 + index, 100)),
        ))
    # The former 64-segment cap kept only the last 64 packets of a session.
    assert len(client.mowing_map_runtime_overlay(scene)["trail"]) > 64
    assert len(client.mowing_map_runtime_overlay(scene)["trail"]) <= MAX_TRAIL_SEGMENTS


def test_repeated_corner_windows_become_one_line():
    """Packets resend the same corner window until the mower turns (seen on a
    LiDAX Ultra 1000): 222 segments for 33 distinct points. Kept as-is the
    map card drops the whole trail above its segment budget."""
    client = tracked_client()
    scene = _scene(client)
    before = len(client.mowing_map_runtime_overlay(scene)["trail"])
    lanes = [(100 + 20 * n, 100 if n % 2 == 0 else 400) for n in range(12)]
    index = 0
    for start in range(len(lanes) - 2):
        window = tuple(lanes[start:start + 3])
        for _ in range(20):
            publish(
                client,
                hex=f"window-{index}",
                candidate_runtime_track_segments=(window,),
            )
            index += 1
    trail = client.mowing_map_runtime_overlay(scene)["trail"]
    assert len(trail) == before + 1
    assert [tuple(point) for point in trail[-1]] == [
        tuple(scene.projection.point(*point)) for point in lanes
    ]


def test_windows_sharing_one_endpoint_stay_separate():
    client = tracked_client()
    scene = _scene(client)
    before = len(client.mowing_map_runtime_overlay(scene)["trail"])
    publish(
        client, hex="a", candidate_runtime_track_segments=(((150, 150), (250, 150)),)
    )
    publish(
        client, hex="b", candidate_runtime_track_segments=(((250, 150), (250, 300)),)
    )
    assert len(client.mowing_map_runtime_overlay(scene)["trail"]) == before + 2


@pytest.mark.parametrize("task_id", [100, None])
@pytest.mark.parametrize("same_bytes", [False, True])
def test_active_mission_replacement_starts_a_new_trail(task_id, same_bytes):
    """A fresh mission cannot inherit history even when task identity repeats."""
    client = tracked_client()
    _label_mission(client, 7)
    scene = _scene(client)
    packet_hex = client._last_runtime_track_blob_hex if same_bytes else "replacement"
    blob = replace(
        a1_pro_packet(), received_at=datetime.now(UTC).isoformat(), hex=packet_hex,
        candidate_runtime_task_id=task_id,
        candidate_runtime_track_segments=(((200, 200), (300, 200)),),
    )
    client.update_runtime_live_tracking(
        blob, active=True, map_index=0, mission_generation=8,
    )
    assert sum(map(len, client.mowing_map_runtime_overlay(scene)["trail"])) == 2
    # A subsequent recharge cannot preserve the prior mission under its new label.
    _dock_an_hour_ago(client)
    _resume(client, 8)
    expected_points = 4 if task_id is not None else 2
    overlay = client.mowing_map_runtime_overlay(scene)
    assert sum(map(len, overlay["trail"])) == expected_points


def test_long_mission_stays_within_point_budget_after_recharge():
    """Both retained history and the displayed overlay honor the point limit."""
    client = tracked_client()
    _label_mission(client, 7)
    scene = _scene(client)
    for index in range(MAX_TRAIL_POINTS // 2 + 10):
        # Distinct windows sharing one endpoint at most: none can be joined.
        x, y = 100 + index % 400, 100 + index // 400
        publish(client, hex=f"budget-{index}", candidate_runtime_track_segments=(
            ((x, y), (x + 1, y)),
        ))
    _dock_an_hour_ago(client)
    _resume(client, 7)
    details = client._sync_get_vector_map_details()
    assert details["runtime_track_point_count"] == MAX_TRAIL_POINTS
    overlay = client.mowing_map_runtime_overlay(scene)
    # The card drops the whole trail above MAX_TRAIL_SEGMENTS: newest ones only.
    assert len(overlay["trail"]) == MAX_TRAIL_SEGMENTS
    assert sum(map(len, overlay["trail"])) <= MAX_TRAIL_POINTS


def _gap(client, gap):
    if gap == "expiry":
        _expire(client)
    elif gap == "revocation":
        client.runtime_map_identity_expires_at = None
    else:
        client.update_runtime_live_tracking(None, active=True, map_index=None)


@pytest.mark.parametrize("gap", ["expiry", "revocation", "unscoped"])
def test_labelled_mission_keeps_its_trail_visible_through_a_verification_gap(gap):
    """A lapsed lease suspends the trail; a viewer must not see it blink away."""
    client = tracked_client()
    _label_mission(client, 7)
    scene = _scene(client)
    assert sum(map(len, client.mowing_map_runtime_overlay(scene)["trail"])) == 3
    _gap(client, gap)
    bridged = client.mowing_map_runtime_overlay(scene)
    assert bridged["position_status"] == "last_known"
    assert sum(map(len, bridged["trail"])) == 3
    # Renewed lease and a short packet without a task id: the slot is scoped
    # again, but recovery still waits for task-bearing evidence (seen live).
    _renew(client)
    publish(client, hex="short-pose", candidate_runtime_task_id=None,
            candidate_runtime_track_segments=())
    assert client._runtime_live_map_index == 0
    assert client._runtime_live_track_segments == ()
    renewed = client.mowing_map_runtime_overlay(scene)
    assert sum(map(len, renewed["trail"])) == 3
    # Display only: the suspended trail is still restored once, not doubled.
    _next_packet(client)
    overlay = client.mowing_map_runtime_overlay(scene)
    assert overlay["position_status"] == "current"
    assert sum(map(len, overlay["trail"])) == 5


@pytest.mark.parametrize("boundary", ["too_old", "new_mission", "inactive"])
def test_verification_gap_bridge_stays_within_its_mission_and_window(boundary):
    client = tracked_client()
    _label_mission(client, 7)
    scene = _scene(client)
    _expire(client)
    if boundary == "too_old":
        owner = import_module(client.update_runtime_live_tracking.__module__)
        with patch.object(owner, "datetime") as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(seconds=91)
            assert client._suspended_trail_for_display(
                scene.map_index, scene.position_identity,
            ) == ()
        return
    if boundary == "new_mission":
        client._runtime_mission_generation = 8
    else:
        client.update_runtime_live_tracking(None, active=False)
    assert client.mowing_map_runtime_overlay(scene)["trail"] == []


def test_long_joined_segment_keeps_its_newest_points():
    """A joined segment over the point budget is trimmed, never dropped whole."""
    from custom_components.dreame_lawn_mower.dreame_lawn_mower_client import (
        client_tracking,
    )

    bounded_runtime_trail = client_tracking.bounded_runtime_trail

    line = tuple((n, n % 7) for n in range(MAX_TRAIL_POINTS + 50))
    windows = tuple(line[n:n + 3] for n in range(len(line) - 2))
    bounded = bounded_runtime_trail(windows)
    assert len(bounded) == 1
    assert bounded[0] == line[-MAX_TRAIL_POINTS:]


def test_active_legacy_mission_clears_camera_trail_with_stale_position():
    client = tracked_client()
    assert client._sync_get_vector_map_details()["runtime_track_point_count"] == 3
    client._latest_snapshot = SimpleNamespace(
        available=True, activity="mowing", mowing=True,
        mowing_session_active=True, task_resumable=True,
        task_status_source="fresh_legacy_properties",
    )

    tracker = import_module(type(client._position_tracker).__module__)
    with patch.object(tracker, "datetime") as clock:
        clock.now.return_value = datetime.now(UTC) + timedelta(minutes=2)
        details = client._sync_get_vector_map_details()

    assert details["position_status"] == "last_known"
    assert details["has_live_path"] is False
    assert "runtime_track_point_count" not in details


def test_resumable_docked_mission_keeps_its_observed_route():
    client = tracked_client()
    _label_mission(client, 7)
    scene = _scene(client)
    initial = client.mowing_map_runtime_overlay(scene)["trail"]
    assert sum(map(len, initial)) == 3

    client._latest_snapshot = SimpleNamespace(
        available=True, docked=True, activity="docked", state="charging",
        mowing_session_active=True, task_resumable=True,
    )
    client.update_runtime_live_tracking(None, active=False, mission_generation=7)
    paused = client.mowing_map_runtime_overlay(scene)
    assert paused["trail"] == initial
    assert paused["trail_status"] == "paused"
    assert paused["coverage_available"] is False
    assert client._sync_get_vector_map_details()["runtime_track_point_count"] == 3

    client._latest_snapshot.mowing_session_active = False
    assert not client.mowing_map_runtime_overlay(scene)["trail"]
    client._latest_snapshot.mowing_session_active = True
    client.update_runtime_live_tracking(None, active=False, mission_generation=8)
    assert not client.mowing_map_runtime_overlay(scene)["trail"]


def test_app_fallback_does_not_bind_a_batch_path_without_batch_geometry():
    client = tracked_client()
    client._sync_get_vector_map_batch_data = lambda: {"M_PATH.0": "[[10,10],[20,20]]"}
    client._latest_snapshot = SimpleNamespace(
        available=True, docked=True, activity="docked",
        mowing_session_active=True, task_resumable=True,
    )
    client.update_runtime_live_tracking(None, active=False)
    scene = _scene(client)
    overlay = client.mowing_map_runtime_overlay(scene)
    assert not overlay["trail"]
    assert not overlay.get("reported_trail")
