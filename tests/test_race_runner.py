"""Offline tests for ProgressTracker, RaceRunner (11 scenarios), Spotlight, exits, and LocalStatsStore."""

from __future__ import annotations

import threading
from pathlib import Path

from a9auto.domain.models import ActionEvent, IncidentSnapshot, RaceConfig, RaceResult
from a9auto.domain.repository import TrackRepository
from a9auto.domain.rules import FALLBACK_ROUTE, MODE_MP2, MODE_SPOTLIGHT
from a9auto.engine.race_runner import ProgressTracker, RaceExitMonitor, RaceRunner, resolve_race_route
from a9auto.engine.stats import LocalStatsStore

from conftest import FakeClock, RecordingBackend


DATA_TRACKS = Path(__file__).resolve().parent.parent / "data" / "tracks"


def test_progress_tracker_anti_spike_rejects_single_frame_and_confirms_on_second() -> None:
    tracker = ProgressTracker(
        anti_spike_enabled=True,
        max_jump_per_sec=24.0,
        max_single_jump=12,
        min_dt=0.5,
        confirm_frames=2,
        catchup_window=2,
    )

    # Establish baseline at t=0.0 -> progress=10
    u0 = tracker.update(10, 0.0)
    assert u0.accepted is True and u0.progress == 10

    # Single-frame OCR spike: 10 -> 45 in 0.2s (>12% in <0.5s) -> rejected!
    u_spike = tracker.update(45, 0.2)
    assert u_spike.accepted is False
    assert u_spike.spike_rejected is True
    assert tracker.max_progress == 10

    # Next frame returns to normal reading 11 -> clears pending spike and accepts 11
    u_norm = tracker.update(11, 0.4)
    assert u_norm.accepted is True
    assert u_norm.spike_rejected is False
    assert tracker.max_progress == 11

    # Genuine large jump confirmed by 2 consecutive readings (11 -> 35 at 0.6s, then 36 at 0.8s)
    u_j1 = tracker.update(35, 0.6)
    assert u_j1.accepted is False and u_j1.spike_rejected is True
    u_j2 = tracker.update(36, 0.8)
    assert u_j2.accepted is True and u_j2.spike_rejected is False
    assert tracker.max_progress == 36


def test_progress_tracker_small_gap_catchup_window() -> None:
    tracker = ProgressTracker(catchup_window=2)
    assert tracker.update(24, 0.0).catchup_points == ()

    # Gap of 2 (24 -> 26): emits missed checkpoint (25,)
    u26 = tracker.update(26, 0.2)
    assert u26.accepted is True
    assert u26.catchup_points == (25,)

    # Gap of 3 (26 -> 29 > catchup_window=2): no catchup emitted
    u29 = tracker.update(29, 0.5)
    assert u29.accepted is True
    assert u29.catchup_points == ()


def test_race_runner_catchup_dispatches_missed_actions_before_current() -> None:
    clock = FakeClock(100.0)
    backend = RecordingBackend()
    nav = [
        ActionEvent(24, "L", 0.0, 0.0),
        ActionEvent(25, "R", 0.0, 0.3),  # missed during 24->26 jump; catch-up fires at delay=0.0!
        ActionEvent(26, "YY-2", 0.0, 0.0),
    ]
    runner = RaceRunner(
        RaceConfig(mode=MODE_MP2, track_key="TEST", catchup_window=2),
        navigation=nav,
        backend=backend,
        clock=clock,
        sleep_fn=clock.sleep,
        start_scheduler_thread=False,
    )

    runner.step(progress_override=24, run_scheduler_step=True)
    clock.advance(0.2)
    sample = runner.step(progress_override=26, run_scheduler_step=True)

    assert sample["catchup_points"] == [25]
    # Both catch-up R (immediate) and current 26 YY-2 fired in order
    assert [c[1][0] for c in backend.calls] == ["L", "R", "YY-2"]
    runner.cleanup()


def test_race_runner_11_scenarios_replay(tmp_path: Path) -> None:
    """Deterministic offline replay covering all 11 core race scenarios."""
    repo = TrackRepository(DATA_TRACKS, auto_reload=False)
    stats = LocalStatsStore(tmp_path / "stats.jsonl")

    # Scenario 1: Standard percent route replay (MP2 with slipstream force_improve)
    actions, track_cn, key, src, unsup = resolve_race_route(
        MODE_MP2,
        repository=repo,
        ocr_track_info={"tracken": "GRAVEL GROOVES", "trackcn": "碎石沟"},
        mode_config={"滑流模式": True},
    )
    assert not unsup and key == "GRAVEL GROOVES" and len(actions) > 10
    clock = FakeClock(0.0)
    backend = RecordingBackend()
    r1 = RaceRunner(
        RaceConfig(mode=MODE_MP2, track_key=key, track_name_cn=track_cn, car_name="H2S"),
        navigation=actions,
        backend=backend,
        stats_store=stats,
        clock=clock,
        sleep_fn=clock.sleep,
        start_scheduler_thread=False,
        route_source=src,
    )
    for p in range(0, 60, 2):
        clock.advance(0.5)
        r1.step(progress_override=p, run_scheduler_step=True)
    clock.advance(50.0)  # total 65s > 60s
    r1.step(progress_override=95, page_name="race_results", run_scheduler_step=True)
    res1 = r1.finalize(rank=1)
    r1.cleanup()
    assert res1.exit_reason == "settlement"
    assert res1.counted is True
    assert res1.rank == 1
    assert res1.dispatched_actions > 0

    # Scenario 2: Distance-mode route with ghost leading digit correction
    clock2 = FakeClock(0.0)
    backend2 = RecordingBackend()
    r2 = RaceRunner(
        RaceConfig(mode="自定义", track_key="COLLECTOR", track_name_cn="收藏者", distance_mode=True),
        navigation=[ActionEvent(25, "L", 0.0, 0.0), ActionEvent(27, "R", 0.0, 0.0)],
        backend=backend2,
        clock=clock2,
        sleep_fn=clock2.sleep,
        start_scheduler_thread=False,
    )
    r2.step(distance_override=250, run_scheduler_step=True)  # 25
    clock2.advance(0.5)
    r2.step(distance_override=1270, run_scheduler_step=True)  # ghost '1' stripped -> 270 -> 27
    assert [c[1][0] for c in backend2.calls] == ["L", "R"]
    r2.cleanup()

    # Scenario 3: Spotlight single-route branch (sign match -> L + YY-2 at delay=1.8s, throttling 1.0s/0.1s)
    clock3 = FakeClock(0.0)
    backend3 = RecordingBackend()
    r3 = RaceRunner(
        RaceConfig(mode=MODE_SPOTLIGHT, track_key="Spotlight", track_name_cn="聚光灯-阶段1", distance_mode=True),
        navigation=[ActionEvent(1, "X", 0.0, 0.0)],  # len == 1 activates is_spotlight_single
        backend=backend3,
        clock=clock3,
        sleep_fn=clock3.sleep,
        start_scheduler_thread=False,
    )
    assert r3.is_spotlight_single is True
    r3.step(distance_override=100, read_sign=lambda: ("L", True), run_scheduler_step=True)
    assert [c[1][0] for c in backend3.calls] == ["L"]  # YY-2 scheduled at +1.8s
    clock3.advance(0.5)  # within 1.0s throttle -> cached distance reused, no new progress
    s_throttled = r3.step(distance_override=120, read_sign=lambda: ("R", False), run_scheduler_step=True)
    assert s_throttled["distance_raw"] is None
    clock3.advance(1.4)  # total +1.9s -> YY-2 fires & distance throttle expired
    r3.step(distance_override=150, read_sign=lambda: ("R", False), run_scheduler_step=True)
    assert [c[1][0] for c in backend3.calls] == ["L", "YY-2", "R"]
    r3.cleanup()

    # Scenario 4: Empty-route fallback schedules YY-2 per accepted progress
    clock4 = FakeClock(0.0)
    backend4 = RecordingBackend()
    r4 = RaceRunner(
        RaceConfig(mode=MODE_MP2, track_key="EMPTY"),
        navigation=[],
        backend=backend4,
        clock=clock4,
        sleep_fn=clock4.sleep,
        start_scheduler_thread=False,
    )
    r4.step(progress_override=5, run_scheduler_step=True)
    clock4.advance(0.5)
    r4.step(progress_override=6, run_scheduler_step=True)
    assert [c[1][0] for c in backend4.calls] == ["YY-2", "YY-2"]
    r4.cleanup()

    # Scenario 5: Unsupported track resolves to FALLBACK_ROUTE and records single unsupported count
    fb_actions, _, _, fb_src, is_unsup = resolve_race_route(
        MODE_MP2,
        repository=repo,
        ocr_track_info={"tracken": "NON_EXISTENT_TRACK_XYZ", "trackcn": "未知赛道"},
    )
    assert fb_actions == list(FALLBACK_ROUTE)
    assert fb_src == "fallback" and is_unsup is True
    clock5 = FakeClock(0.0)
    r5 = RaceRunner(
        RaceConfig(mode=MODE_MP2, track_key="NON_EXISTENT_TRACK_XYZ", track_name_cn="未知赛道"),
        navigation=fb_actions,
        stats_store=stats,
        clock=clock5,
        sleep_fn=clock5.sleep,
        start_scheduler_thread=False,
        route_source=fb_src,
        unsupported_track=True,
    )
    clock5.advance(65.0)
    r5.step(progress_override=99, page_name="continue_page", run_scheduler_step=True)
    r5.finalize()
    r5.cleanup()

    # Scenario 6: 60s interrupted exit (connect_error -> counted=False, emits incident)
    incidents: list[IncidentSnapshot] = []
    clock6 = FakeClock(0.0)
    r6 = RaceRunner(
        RaceConfig(mode=MODE_MP2, track_key="T6"),
        navigation=[ActionEvent(10, "L", 0.0, 0.0)],
        on_incident=incidents.append,
        clock=clock6,
        sleep_fn=clock6.sleep,
        start_scheduler_thread=False,
    )
    clock6.advance(61.0)
    r6.step(progress_override=10, page_name="connect_error")
    res6 = r6.finalize()
    r6.cleanup()
    assert res6.exit_reason == "interrupted" and res6.counted is False
    assert len(incidents) == 1 and incidents[0].reason == "race_interrupted"

    # Scenario 7: 60s next_button exit (has_next=True -> counted=False)
    clock7 = FakeClock(0.0)
    r7 = RaceRunner(
        RaceConfig(mode=MODE_MP2, track_key="T7"),
        navigation=[ActionEvent(10, "L", 0.0, 0.0)],
        clock=clock7,
        sleep_fn=clock7.sleep,
        start_scheduler_thread=False,
    )
    clock7.advance(62.0)
    r7.step(progress_override=20, page_name="empty", has_next=True)
    res7 = r7.finalize()
    r7.cleanup()
    assert res7.exit_reason == "next_button" and res7.counted is False

    # Scenario 8: 60s stuck_before_race (10 identical select_car pages -> incident)
    incidents8: list[IncidentSnapshot] = []
    clock8 = FakeClock(0.0)
    r8 = RaceRunner(
        RaceConfig(mode=MODE_MP2, track_key="T8"),
        navigation=[ActionEvent(10, "L", 0.0, 0.0)],
        on_incident=incidents8.append,
        clock=clock8,
        sleep_fn=clock8.sleep,
        start_scheduler_thread=False,
    )
    clock8.advance(61.0)
    for _ in range(10):
        clock8.advance(0.5)
        r8.step(progress_override=-1, page_name="select_car")
    res8 = r8.finalize()
    r8.cleanup()
    assert res8.exit_reason == "stuck_before_race"
    assert len(incidents8) == 1 and incidents8[0].reason == "race_stuck_before_race"

    # Scenario 9: 300s hard timeout exit -> emits incident
    incidents9: list[IncidentSnapshot] = []
    clock9 = FakeClock(0.0)
    r9 = RaceRunner(
        RaceConfig(mode=MODE_MP2, track_key="T9"),
        navigation=[ActionEvent(10, "L", 0.0, 0.0)],
        on_incident=incidents9.append,
        clock=clock9,
        sleep_fn=clock9.sleep,
        start_scheduler_thread=False,
    )
    clock9.advance(301.0)
    r9.step(progress_override=50, page_name="racing")
    res9 = r9.finalize()
    r9.cleanup()
    assert res9.exit_reason == "timeout" and res9.counted is False
    assert len(incidents9) == 1 and incidents9[0].reason == "race_timeout"

    # Scenario 10: Short-route navigation_finish at progress 99 + Dry-Run zero backend presses
    clock10 = FakeClock(0.0)
    backend10 = RecordingBackend()
    r10 = RaceRunner(
        RaceConfig(mode=MODE_MP2, track_key="T10", dry_run=True, anti_spike_enabled=False),
        navigation=[ActionEvent(50, "B", 1.5, 0.0), ActionEvent(95, "YY-2", 0.0, 0.0)],
        backend=backend10,
        clock=clock10,
        sleep_fn=clock10.sleep,
        start_scheduler_thread=False,
    )
    r10.step(progress_override=50, run_scheduler_step=True)
    r10.step(progress_override=95, run_scheduler_step=True)
    r10.step(progress_override=99, run_scheduler_step=True)
    res10 = r10.finalize()
    r10.cleanup()
    assert res10.exit_reason == "navigation_finish"
    assert res10.dry_run is True
    assert res10.dispatched_actions == 2
    assert backend10.calls == [], "Dry-run RaceRunner must never invoke backend (even on cleanup)"

    # Scenario 11: Stop-event cancellation halts race loop cleanly
    stop_evt = threading.Event()
    stop_evt.set()
    clock11 = FakeClock(0.0)
    r11 = RaceRunner(
        RaceConfig(mode=MODE_MP2, track_key="T11"),
        navigation=[ActionEvent(10, "L", 0.0, 0.0)],
        clock=clock11,
        sleep_fn=clock11.sleep,
        stop_event=stop_evt,
        start_scheduler_thread=False,
    )
    res11 = r11.run()
    assert res11.exit_reason == "cancelled"

    # Verify LocalStatsStore persistence and NO double-counting of unsupported tracks
    summary = stats.summary()
    assert summary["total_races"] == 2
    assert summary["counted_races"] == 2
    assert summary["avg_rank"] == 1.0
    assert summary["unsupported_tracks"].get("NON_EXISTENT_TRACK_XYZ") == 1, (
        f"Expected unsupported track count == 1 (not double-counted), got {summary['unsupported_tracks']}"
    )
    assert summary["unsupported_track_count"] == 1


def test_local_stats_store_persistence_and_summary(tmp_path: Path) -> None:
    store_path = tmp_path / "logs" / "stats.jsonl"
    store = LocalStatsStore(store_path)

    store.record_race(
        RaceResult(
            mode=MODE_MP2,
            track_key="GRAVEL GROOVES",
            track_name_cn="碎石沟",
            car_name="H2S",
            started_at=10.0,
            ended_at=75.0,
            duration_s=65.0,
            max_progress=100,
            exit_reason="settlement",
            counted=True,
            rank=1,
        )
    )
    store.record_race(
        RaceResult(
            mode="寻车",
            track_key="CAR HUNT",
            track_name_cn="寻车赛道",
            car_name="VIPER",
            started_at=100.0,
            ended_at=150.0,
            duration_s=50.0,
            max_progress=100,
            exit_reason="settlement",
            counted=True,
            rank=3,
            dry_run=True,
        )
    )
    store.record_restart(reason="black_screen_timeout", mode=MODE_MP2)
    store.record_unsupported_track("MYSTERY TRACK", mode=MODE_MP2)

    # Re-open from disk to prove pure local JSONL persistence
    reloaded = LocalStatsStore(store_path)
    summary = reloaded.summary()
    assert summary["total_races"] == 2
    assert summary["counted_races"] == 2
    assert summary["dry_run_races"] == 1
    assert summary["avg_duration_s"] == 57.5
    assert summary["avg_rank"] == 2.0
    assert summary["ranks"] == {"1": 1, "3": 1}
    assert summary["by_mode"] == {MODE_MP2: 1, "寻车": 1}
    assert summary["by_car"] == {"H2S": 1, "VIPER": 1}
    assert summary["restarts"] == 1
    assert summary["unsupported_track_count"] == 1
    assert len(reloaded.recent_races(limit=1)) == 1
