"""Race execution engine: ProgressTracker, RaceExitMonitor, and RaceRunner."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from a9auto.domain.models import (
    ActionEvent,
    IncidentSnapshot,
    RaceConfig,
    RaceResult,
    TrackRoute,
)
from a9auto.domain.repository import TrackRepository
from a9auto.domain.rules import (
    COUNT_RACE_PAGES,
    FALLBACK_ROUTE,
    MODE_BOUNTY_RACING,
    MODE_CAR_HUNT,
    MODE_CAREER,
    MODE_CUSTOM_EVENT,
    MODE_LEGENDARY_HUNT,
    MODE_MP2,
    MODE_SHOWROOM,
    MODE_SPECIAL_HUNT,
    MODE_SPOTLIGHT,
    RACE_END_PAGES,
    get_actions_for_progress,
    normalize_distance_progress,
)
from a9auto.engine.scheduler import AsyncActionScheduler
from a9auto.engine.stats import LocalStatsStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProgressUpdate:
    """Result of feeding a single progress observation into ProgressTracker."""

    progress: int
    previous: int
    accepted: bool
    spike_rejected: bool = False
    catchup_points: tuple[int, ...] = ()


class ProgressTracker:
    """High-watermark progress tracker with anti-spike filter and catch-up window.

    Replaces legacy `ProgessManager`:
      - Rejects sudden single-frame jumps exceeding `max_jump_per_sec * max(dt, min_dt)`
        (default >12% in <0.5s) unless confirmed by `confirm_frames` consecutive readings.
      - Emits missed integer progress checkpoints in `(prev, current)` when progress
        advances smoothly within `catchup_window` (e.g. `24 -> 26` yields `(25,)`).
    """

    def __init__(
        self,
        *,
        anti_spike_enabled: bool = True,
        max_jump_per_sec: float = 24.0,
        max_single_jump: int | None = 12,
        min_dt: float = 0.5,
        confirm_frames: int = 2,
        catchup_window: int = 2,
    ) -> None:
        self.anti_spike_enabled = anti_spike_enabled
        self.max_jump_per_sec = float(max_jump_per_sec)
        self.max_single_jump = max_single_jump
        self.min_dt = float(min_dt)
        self.confirm_frames = max(1, int(confirm_frames))
        self.catchup_window = max(0, int(catchup_window))

        self.history_progress: list[int] = [-1]
        self.max_progress: int = -1
        self._last_accepted_time: float | None = None
        self._pending_spike_value: int | None = None
        self._pending_spike_count: int = 0

    @property
    def accepted_progress(self) -> list[int]:
        return self.history_progress[1:]

    def get(self) -> int:
        return self.history_progress[-1]

    def put(self, progress: int) -> None:
        """Direct compatibility setter preserving monotonic history list."""
        if progress == self.history_progress[-1]:
            return
        self.history_progress.append(progress)
        if progress > self.max_progress:
            self.max_progress = progress

    def _allowed_jump(self, dt: float) -> float:
        rate_limit = self.max_jump_per_sec * max(dt, self.min_dt)
        if self.max_single_jump is not None and dt < self.min_dt:
            return float(self.max_single_jump)
        if self.max_single_jump is not None:
            return max(float(self.max_single_jump), self.max_jump_per_sec * dt)
        return rate_limit

    def update(self, progress: int, now: float) -> ProgressUpdate:
        """Evaluate a new progress reading at monotonic timestamp `now`."""
        prev = self.max_progress
        if progress < 0:
            self._pending_spike_value = None
            self._pending_spike_count = 0
            return ProgressUpdate(progress=progress, previous=prev, accepted=False)

        if progress <= prev:
            # Normal reading at or below high watermark clears any pending spike
            self._pending_spike_value = None
            self._pending_spike_count = 0
            return ProgressUpdate(progress=progress, previous=prev, accepted=False)

        # Check anti-spike filter when we already have an accepted baseline
        if (
            self.anti_spike_enabled
            and prev >= 0
            and self._last_accepted_time is not None
        ):
            dt = max(0.0, float(now) - self._last_accepted_time)
            delta = progress - prev
            allowed = self._allowed_jump(dt)
            if delta > allowed:
                if (
                    self._pending_spike_value is not None
                    and -1 <= (progress - self._pending_spike_value) <= 5
                ):
                    self._pending_spike_count += 1
                    self._pending_spike_value = progress
                else:
                    self._pending_spike_value = progress
                    self._pending_spike_count = 1

                if self._pending_spike_count < self.confirm_frames:
                    logger.debug(
                        "Anti-spike rejected jump %d -> %d (dt=%.3fs, allowed=%.1f, confirm=%d/%d)",
                        prev,
                        progress,
                        dt,
                        allowed,
                        self._pending_spike_count,
                        self.confirm_frames,
                    )
                    return ProgressUpdate(
                        progress=progress,
                        previous=prev,
                        accepted=False,
                        spike_rejected=True,
                    )
                # Confirmed by consecutive readings; fall through and accept

        # Accept new high-watermark progress
        self._pending_spike_value = None
        self._pending_spike_count = 0
        self.put(progress)
        self._last_accepted_time = float(now)

        catchup: tuple[int, ...] = ()
        if prev >= 0 and self.catchup_window > 0:
            gap = progress - prev
            if 1 < gap <= self.catchup_window:
                catchup = tuple(range(prev + 1, progress))

        return ProgressUpdate(
            progress=progress,
            previous=prev,
            accepted=True,
            spike_rejected=False,
            catchup_points=catchup,
        )


@dataclass
class RaceExitMonitor:
    """Deterministic race exit state reducer (60s page polling + 300s hard timeout)."""

    started_at: float
    exit_check_after_s: float = 60.0
    hard_timeout_s: float = 300.0
    pages: deque[str] = field(default_factory=lambda: deque(maxlen=10))
    reason: str | None = None
    counted: bool = False
    page_name: str | None = None

    def observe(
        self,
        now: float,
        *,
        page_name: str | None = None,
        has_next: bool = False,
        progress: int | None = None,
        no_progress_count: int | None = None,
    ) -> str | None:
        if self.reason is not None:
            return self.reason
        elapsed = now - self.started_at
        self.page_name = page_name
        if elapsed > self.exit_check_after_s:
            if page_name:
                self.pages.append(page_name)
            if page_name in RACE_END_PAGES:
                self.reason = (
                    "settlement" if page_name in COUNT_RACE_PAGES else "interrupted"
                )
                self.counted = page_name in COUNT_RACE_PAGES
            elif has_next:
                self.reason = "next_button"
                self.counted = False
            elif (
                len(self.pages) == self.pages.maxlen
                and len(set(self.pages)) == 1
                and page_name in ("showroom_start", "car_info", "select_car")
            ):
                self.reason = "stuck_before_race"
                self.counted = False
        if self.reason is None and elapsed > self.hard_timeout_s:
            self.reason = "timeout"
            self.counted = False
        return self.reason


def resolve_race_route(
    mode: str,
    *,
    repository: TrackRepository,
    ocr_track_info: dict[str, Any] | None = None,
    pre_recognized_track: dict[str, Any] | None = None,
    mode_config: dict[str, Any] | None = None,
    showroom_feature: str | None = None,
    showroom_stage: int | None = None,
    force_improve: bool = False,
) -> tuple[list[ActionEvent], str, str, str, bool]:
    """Resolve `(actions, track_cn, route_key, route_source, unsupported)` for a race.

    Prefers `pre_recognized_track` captured during `loading_race` over late
    `ocr_track_info` so track identity is preserved once the loading banner fades.
    """
    track = pre_recognized_track if pre_recognized_track else (ocr_track_info or {})
    track_cn = str(track.get("trackcn") or "收藏者")
    recognized = str(track.get("tracken") or "")
    cfg = mode_config or {}
    default_key = ""

    if mode == MODE_CAR_HUNT:
        default_key = "CAR HUNT"
    elif mode == MODE_LEGENDARY_HUNT:
        default_key = "LEGENDARY HUNT"
    elif mode == MODE_SPECIAL_HUNT:
        default_key = f"SPECIAL HUNT {cfg.get('STAGE', 1)}"
    elif mode == MODE_SHOWROOM and showroom_feature and showroom_feature != "Not Supported":
        stage = showroom_stage if showroom_stage is not None else cfg.get("STAGE", 1)
        default_key = f"SHOWROOM {showroom_feature} {stage}"
    elif mode == MODE_CAREER:
        default_key = f"CAREER {cfg.get('位置', cfg.get('position', 2))}"
    elif mode == MODE_CUSTOM_EVENT:
        default_key = "CUSTOM EVENT"
    elif mode == MODE_SPOTLIGHT:
        track_cn = f"聚光灯-阶段{cfg.get('STAGE', 0)}"
        return [], track_cn, "Spotlight", "spotlight", False
    elif mode == MODE_BOUNTY_RACING:
        track_cn = "赏金竞速"

    eff_force = bool(force_improve) or (
        mode == MODE_MP2 and bool(cfg.get("滑流模式", cfg.get("slipstream", False)))
    )
    key = default_key or recognized

    actions: list[ActionEvent] | None = None
    route: TrackRoute | None = None
    if key:
        actions, route = repository.get_navigation(
            key, force_improve=eff_force, track_name_cn=track_cn
        )
    if not actions and recognized and recognized != key:
        actions, route = repository.get_navigation(
            recognized, force_improve=eff_force, track_name_cn=track_cn
        )
    if not actions:
        return list(FALLBACK_ROUTE), track_cn, key, "fallback", True

    return actions, track_cn, key, (route.source if route else ""), False


def _spotlight_actions(
    read_sign: Callable[[], tuple[str | None, bool]] | None,
) -> list[ActionEvent]:
    if read_sign is None:
        return []
    action, add_yy = read_sign()
    if not action:
        return []
    events = [ActionEvent(progress=0, action=action, duration=0.0, delay=0.0)]
    if add_yy:
        events.append(ActionEvent(progress=0, action="YY-2", duration=0.0, delay=1.8))
    return events


class RaceRunner:
    """Coordinates capture -> OCR -> ProgressTracker -> AsyncActionScheduler -> InputBackend."""

    def __init__(
        self,
        config: RaceConfig,
        *,
        navigation: Sequence[ActionEvent | Sequence[Any]] | None = None,
        route: TrackRoute | None = None,
        backend: Any = None,
        ocr: Any = None,
        frame_provider: Any = None,
        template_matcher: Any = None,
        page_fsm: Any = None,
        scheduler: AsyncActionScheduler | None = None,
        stats_store: LocalStatsStore | None = None,
        on_incident: Callable[[IncidentSnapshot], Any] | None = None,
        on_progress: Callable[[ProgressUpdate], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        stop_event: threading.Event | None = None,
        route_source: str = "",
        unsupported_track: bool = False,
        start_scheduler_thread: bool = True,
        pre_recognized_track: dict[str, Any] | None = None,
        ensure_touchdrive: bool = True,
        settlement_wait_s: float = 15.0,
    ) -> None:
        self.config = config
        self.pre_recognized_track: dict[str, Any] | None = (
            dict(pre_recognized_track) if pre_recognized_track else None
        )
        if self.pre_recognized_track:
            if not self.config.track_key and self.pre_recognized_track.get("tracken"):
                self.config.track_key = str(self.pre_recognized_track["tracken"])
            if not self.config.track_name_cn and self.pre_recognized_track.get("trackcn"):
                self.config.track_name_cn = str(self.pre_recognized_track["trackcn"])

        self.backend = backend
        self.ocr = ocr
        self.frame_provider = frame_provider
        self.template_matcher = template_matcher
        self.page_fsm = page_fsm
        self.stats_store = stats_store
        self.on_incident = on_incident
        self.on_progress = on_progress
        self.clock = clock
        self.sleep_fn = sleep_fn
        self.stop_event = stop_event
        self.route_source = route_source or (route.source if route else "")
        self.unsupported_track = unsupported_track
        self.ensure_touchdrive = bool(ensure_touchdrive)
        self.settlement_wait_s = max(0.0, float(settlement_wait_s))

        if navigation is not None:
            self.navigation: list[ActionEvent] = [
                ev if isinstance(ev, ActionEvent) else ActionEvent.from_tuple(ev)
                for ev in navigation
            ]
        elif route is not None:
            self.navigation = route.effective_actions(force_improve=config.force_improve)
        else:
            self.navigation = []

        if config.distance_mode is not None:
            self.distance_mode = bool(config.distance_mode)
        else:
            self.distance_mode = (
                "收藏者" in config.track_name_cn or "聚光灯" in config.track_name_cn
            )

        self.is_spotlight_mode = config.mode in (MODE_SPOTLIGHT, "spotlight_zh")
        self.is_spotlight_single = self.is_spotlight_mode and len(self.navigation) == 1

        self.max_navi_progress = (
            10_000
            if self.distance_mode
            else (self.navigation[-1].progress if self.navigation else 99)
        )

        self._owns_scheduler = scheduler is None
        self.scheduled_log: list[dict[str, Any]] = []
        self._dispatched_count = 0

        if scheduler is not None:
            self.scheduler = scheduler
        else:
            self.scheduler = AsyncActionScheduler(
                backend=backend,
                clock=clock,
                dry_run=config.dry_run,
                start_thread=start_scheduler_thread,
                on_dispatch=self._record_dispatched,
            )

        self.tracker = ProgressTracker(
            anti_spike_enabled=config.anti_spike_enabled,
            max_jump_per_sec=config.max_jump_per_sec,
            max_single_jump=config.anti_spike_max_jump,
            min_dt=config.anti_spike_min_dt,
            confirm_frames=config.anti_spike_confirm_frames,
            catchup_window=config.catchup_window,
        )

        self.started_at = self.clock()
        self.exit_monitor = RaceExitMonitor(
            started_at=self.started_at,
            exit_check_after_s=config.exit_check_after_s,
            hard_timeout_s=config.hard_timeout_s,
        )

        self.progress: int = -1
        self.no_progress_count: int = 0
        self.same_progress_count: int = 0
        self.processed_progress: list[str] = []
        self._processed_set: set[str] = set()

        self._last_distance: int = -1
        self._cached_distance: int = 0
        self._last_distance_read_at: float | None = None
        self._distance_interval_s: float = config.spotlight_distance_interval_s
        self._last_ocr_cost: float = 0.0

        self.phase: str = "racing"
        self.samples: list[dict[str, Any]] = []
        self._final_rank: int | None = None
        self._race_rating: int | None = None
        self._positions: list[int] = []
        self._last_snapshot: Any = None
        self._touchdriver_checked: bool = False
        self.touchdriver_state: int = -1
        self.touchdriver_toggled: bool = False
        self._finished = False

    def _record_dispatched(self, event: ActionEvent, timestamp: float) -> None:
        self._dispatched_count += 1
        self.scheduled_log.append(
            {
                "timestamp": timestamp,
                "progress": event.progress,
                "action": event.action,
                "duration": event.duration,
                "delay": event.delay,
                "dry_run": self.config.dry_run,
            }
        )

    def _is_cancelled(self) -> bool:
        return self.stop_event is not None and self.stop_event.is_set()

    def _capture_snapshot(self) -> Any:
        if self.frame_provider is None:
            return None
        getter = getattr(self.frame_provider, "get_snapshot", None)
        if callable(getter):
            snap = getter()
            if snap is not None:
                self._last_snapshot = snap
            return snap
        if callable(self.frame_provider):
            snap = self.frame_provider()
            if snap is not None:
                self._last_snapshot = snap
            return snap
        return None

    def _ocr_call(self, method_name: str, snapshot: Any = None, default: Any = None) -> Any:
        if self.ocr is None:
            return default
        fn = getattr(self.ocr, method_name, None)
        if not callable(fn):
            return default
        try:
            if snapshot is not None:
                return fn(snapshot)
            return fn()
        except TypeError:
            try:
                return fn()
            except Exception:
                return default
        except Exception:
            logger.debug("RaceRunner OCR.%s failed", method_name, exc_info=True)
            return default

    def _ocr_get_pos(self, snapshot: Any = None) -> int:
        val = self._ocr_call("get_pos", snapshot, default=-1)
        try:
            return int(val)
        except (TypeError, ValueError):
            return -1

    def _ocr_is_race_result(self, snapshot: Any = None) -> bool:
        return bool(self._ocr_call("is_race_result", snapshot, default=False))

    def _ocr_get_racescore_rating(self, snapshot: Any = None) -> int:
        val = self._ocr_call("get_racescore_rating", snapshot, default=-1)
        try:
            return int(val)
        except (TypeError, ValueError):
            return -1

    def _toggle_touchdrive_on(self) -> None:
        if self.config.dry_run:
            logger.info("[DRY-RUN] TouchDrive OFF detected; would toggle DPAD_UP once")
            return
        if self.backend is None:
            return
        press_group = getattr(self.backend, "press_group", None)
        if callable(press_group):
            try:
                press_group(["DPAD_UP"], hold_s=0.13, gap_s=0.1)
            except TypeError:
                press_group(["DPAD_UP"])
            self.touchdriver_toggled = True
            return
        press = getattr(self.backend, "press", None)
        release = getattr(self.backend, "release", None)
        if callable(press):
            press("DPAD_UP")
            if callable(release):
                release("DPAD_UP")
            self.touchdriver_toggled = True

    def _verify_touchdrive(self, snapshot: Any) -> None:
        """Check TouchDrive state once at race start and toggle ON if OFF (0)."""
        if (
            not self.ensure_touchdrive
            or self._touchdriver_checked
            or self.ocr is None
            or snapshot is None
            or not callable(getattr(self.ocr, "get_touchdriver", None))
        ):
            return
        td_state = self._ocr_call("get_touchdriver", snapshot, default=-1)
        if td_state == 1:
            self.touchdriver_state = 1
            self._touchdriver_checked = True
            logger.debug("TouchDrive verified ON")
        elif td_state == 0:
            self.touchdriver_state = 0
            self._touchdriver_checked = True
            logger.info("TouchDrive detected OFF at race start; toggling ON via DPAD_UP")
            self._toggle_touchdrive_on()
        elif self.tracker.max_progress > 10:
            # Avoid repeated TouchDrive OCR once well into the race
            self._touchdriver_checked = True

    def _read_progress(self, snapshot: Any) -> tuple[int, int | None, float]:
        """Return `(progress, raw_distance_or_None, cost_s)`."""
        if self.ocr is None:
            return -1, None, 0.0

        if self.distance_mode:
            now = self.clock()
            raw_input: int | None = None
            cost = 0.0
            should_read = (
                not self.is_spotlight_single
                or self._last_distance_read_at is None
                or (now - self._last_distance_read_at) > self._distance_interval_s
            )
            if should_read:
                raw_val, cost = self.ocr.get_distance(snapshot)
                raw_input = int(raw_val)
                self._cached_distance = raw_input
                if self.is_spotlight_single:
                    self._last_distance_read_at = now
                    self._distance_interval_s = (
                        self.config.spotlight_miss_interval_s
                        if raw_input == -1
                        else self.config.spotlight_distance_interval_s
                    )
            progress, self._cached_distance = normalize_distance_progress(
                self._cached_distance, self._last_distance
            )
            self._last_distance = self._cached_distance
            return progress, raw_input, float(cost)

        progress, cost = self.ocr.get_progress(snapshot, mode=self.config.mode)
        return int(progress), None, float(cost)

    def _dispatch_for_progress(
        self,
        progress: int,
        *,
        catchup_points: tuple[int, ...] = (),
        now: float,
        snapshot: Any = None,
        read_sign: Callable[[], tuple[str | None, bool]] | None = None,
    ) -> list[ActionEvent]:
        """Schedule actions for catch-up points (immediate) and current progress."""
        scheduled_events: list[ActionEvent] = []

        # 1. Catch-up missed progress points first (immediate delay=0.0)
        if catchup_points and self.navigation and not self.is_spotlight_single:
            allowed_actions = (
                set(self.config.catchup_actions)
                if self.config.catchup_actions is not None
                else None
            )
            for missed in catchup_points:
                mkey = str(missed)
                if mkey in self._processed_set:
                    continue
                missed_events = get_actions_for_progress(missed, self.navigation)
                if allowed_actions is not None:
                    missed_events = [
                        e for e in missed_events if e.action in allowed_actions
                    ]
                for ev in missed_events:
                    immediate = ActionEvent(
                        progress=ev.progress,
                        action=ev.action,
                        duration=ev.duration,
                        delay=0.0,
                    )
                    self.scheduler.schedule(immediate, base_time=now, tag="catchup")
                    scheduled_events.append(immediate)
                self._processed_set.add(mkey)
                self.processed_progress.append(mkey)

        # 2. Current progress actions
        key = str(progress)
        if not self.navigation:
            if key not in self._processed_set:
                fallback = ActionEvent(progress, "YY-2", 0.0, 0.0)
                self.scheduler.schedule(fallback, base_time=now, tag="empty_fallback")
                scheduled_events.append(fallback)
                self._processed_set.add(key)
                self.processed_progress.append(key)
            return scheduled_events

        if self.is_spotlight_single:
            sign_fn = read_sign
            if sign_fn is None and self.template_matcher is not None and snapshot is not None:
                sign_fn = lambda: self.template_matcher.match_sign(snapshot)
            events = _spotlight_actions(sign_fn)
            if events:
                adjusted = [
                    ActionEvent(progress, e.action, e.duration, e.delay)
                    for e in events
                ]
                self.scheduler.schedule_many(adjusted, base_time=now, tag="spotlight")
                scheduled_events.extend(adjusted)
            return scheduled_events

        if key in self._processed_set:
            return scheduled_events

        events = get_actions_for_progress(progress, self.navigation)
        if events:
            self.scheduler.schedule_many(events, base_time=now, tag="route")
            scheduled_events.extend(events)

        if not self.is_spotlight_mode:
            self._processed_set.add(key)
            self.processed_progress.append(key)

        return scheduled_events

    def step(
        self,
        *,
        snapshot: Any = None,
        progress_override: int | None = None,
        distance_override: int | None = None,
        page_name: str | None = None,
        has_next: bool | None = None,
        read_sign: Callable[[], tuple[str | None, bool]] | None = None,
        run_scheduler_step: bool = False,
    ) -> dict[str, Any]:
        """Process a single race frame (supports both live loop and deterministic replay)."""
        if self.phase != "racing":
            return {"phase": self.phase, "terminal": True}

        if self._is_cancelled():
            self.phase = "cancelled"
            self.exit_monitor.reason = "cancelled"
            return {"phase": self.phase, "terminal": True}

        if snapshot is None and progress_override is None and distance_override is None:
            snapshot = self._capture_snapshot()
        elif snapshot is not None:
            self._last_snapshot = snapshot

        # Optional one-time TouchDrive verification at race start
        if snapshot is not None:
            self._verify_touchdrive(snapshot)

        raw_distance: int | None = None
        if distance_override is not None:
            raw_distance = int(distance_override)
            now = self.clock()
            should_read = (
                not self.is_spotlight_single
                or self._last_distance_read_at is None
                or (now - self._last_distance_read_at) > self._distance_interval_s
            )
            if should_read:
                self._cached_distance = raw_distance
                if self.is_spotlight_single:
                    self._last_distance_read_at = now
                    self._distance_interval_s = (
                        self.config.spotlight_miss_interval_s
                        if raw_distance == -1
                        else self.config.spotlight_distance_interval_s
                    )
            else:
                raw_distance = None
            progress, self._cached_distance = normalize_distance_progress(
                self._cached_distance, self._last_distance
            )
            self._last_distance = self._cached_distance
            self._last_ocr_cost = 0.0
        elif progress_override is not None:
            progress = int(progress_override)
            self._last_ocr_cost = 0.0
        else:
            progress, raw_distance, self._last_ocr_cost = self._read_progress(snapshot)

        now = self.clock()
        self.same_progress_count = (
            self.same_progress_count + 1 if progress == self.progress else 0
        )
        self.progress = progress

        update = self.tracker.update(progress, now)
        scheduled: list[ActionEvent] = []
        if update.accepted:
            scheduled = self._dispatch_for_progress(
                update.progress,
                catchup_points=update.catchup_points,
                now=now,
                snapshot=snapshot,
                read_sign=read_sign,
            )
            if self.on_progress is not None:
                self.on_progress(update)

        if progress < 0:
            self.no_progress_count += 1
        else:
            self.no_progress_count = 0

        # Late-race rank sampling (>= 90%) so final rank is captured reliably
        if snapshot is not None and self.ocr is not None and self.tracker.max_progress >= 90:
            pos = self._ocr_get_pos(snapshot)
            if 1 <= pos <= 8:
                self._positions.append(pos)

        if run_scheduler_step:
            self.scheduler.step(now)

        # Evaluate 60s/300s exit conditions
        observed_page = page_name
        observed_next = bool(has_next) if has_next is not None else False
        elapsed = now - self.started_at
        if elapsed > self.config.exit_check_after_s:
            if observed_page is None and self.page_fsm is not None and snapshot is not None:
                match = self.page_fsm.identify(snapshot=snapshot)
                observed_page = match.name
                if has_next is None:
                    observed_next = match.has_next
            if not observed_next and has_next is None and self.ocr is not None and snapshot is not None:
                has_next_fn = getattr(self.ocr, "has_next", None)
                if callable(has_next_fn):
                    observed_next = bool(has_next_fn(snapshot))

        exit_reason = self.exit_monitor.observe(
            now,
            page_name=observed_page,
            has_next=observed_next,
            progress=progress,
            no_progress_count=self.no_progress_count,
        )

        # Check navigation finish boundaries
        max_p = max(0, self.tracker.max_progress)
        short_route_finished = self.max_navi_progress < 100 and max_p >= 99
        long_route_finished = (
            self.max_navi_progress > 100 and max_p >= self.max_navi_progress
        )
        if exit_reason is not None:
            self.phase = exit_reason
        elif short_route_finished or long_route_finished:
            self.phase = "navigation_finish"
            self.exit_monitor.reason = "navigation_finish"

        sample = {
            "observed_at": now,
            "progress": progress,
            "distance_raw": raw_distance,
            "accepted": update.accepted,
            "spike_rejected": update.spike_rejected,
            "catchup_points": list(update.catchup_points),
            "scheduled": [e.to_tuple() for e in scheduled],
            "same_progress_count": self.same_progress_count,
            "no_progress_count": self.no_progress_count,
            "page_name": observed_page,
            "phase": self.phase,
        }
        self.samples.append(sample)
        return sample

    def wait_for_settlement(self, *, max_wait_s: float | None = None) -> bool:
        """Wait up to `settlement_wait_s` (default 15s) after finish for settlement confirmation.

        Polls `is_race_result` / `COUNT_RACE_PAGES` and captures late rank readings.
        Immediately no-ops in offline replay tests when no live frame provider or
        vision subsystem is attached.
        """
        if self.exit_monitor.counted:
            return True
        if self.phase != "navigation_finish" or self._is_cancelled():
            return False
        if self.frame_provider is None or (self.page_fsm is None and self.ocr is None):
            return False

        limit = self.settlement_wait_s if max_wait_s is None else max(0.0, float(max_wait_s))
        if limit <= 0.0:
            return False

        wait_start = self.clock()
        while (self.clock() - wait_start) < limit and not self._is_cancelled():
            snap = self._capture_snapshot()
            if snap is not None:
                page_name: str | None = None
                if self.page_fsm is not None:
                    try:
                        match = self.page_fsm.identify(snapshot=snap)
                        page_name = match.name
                    except Exception:
                        page_name = None

                pos = self._ocr_get_pos(snap)
                if 1 <= pos <= 8:
                    self._positions.append(pos)

                is_result = self._ocr_is_race_result(snap)
                if is_result or (page_name in COUNT_RACE_PAGES):
                    self.exit_monitor.counted = True
                    self.exit_monitor.page_name = page_name or "race_results"
                    self.exit_monitor.reason = "settlement"
                    self.phase = "settlement"
                    if self._final_rank is None and self._positions:
                        self._final_rank = self._positions[-1]
                    return True

                if page_name in RACE_END_PAGES:
                    self.exit_monitor.page_name = page_name
                    return False

            remaining = limit - (self.clock() - wait_start)
            if remaining <= 0:
                break
            self.sleep_fn(min(0.2, remaining))
        return self.exit_monitor.counted

    def run(self, *, max_steps: int | None = None) -> RaceResult:
        """Run the full race loop until finish, settlement, timeout, or cancellation."""
        steps = 0
        try:
            while self.phase == "racing":
                if max_steps is not None and steps >= max_steps:
                    break
                if self._is_cancelled():
                    self.phase = "cancelled"
                    self.exit_monitor.reason = "cancelled"
                    break
                wait_s = (
                    self.config.loop_interval_s - self._last_ocr_cost
                    if self._last_ocr_cost < self.config.loop_interval_s
                    else 0.01
                )
                if wait_s > 0:
                    self.sleep_fn(wait_s)
                sample = self.step()
                steps += 1
                if sample.get("progress", 0) < 0 and self.phase == "racing":
                    self.sleep_fn(self.config.no_progress_sleep_s)
            if self.phase == "navigation_finish":
                self.wait_for_settlement()
            return self.finalize()
        finally:
            self.cleanup()

    def finalize(self, *, rank: int | None = None, snapshot: Any = None) -> RaceResult:
        """Build final RaceResult, emit incident callback if anomalous, and record stats."""
        snap = snapshot if snapshot is not None else self._last_snapshot
        if snap is None and self.frame_provider is not None and self.exit_monitor.counted:
            snap = self._capture_snapshot()

        if rank is not None:
            self._final_rank = rank
        elif self._final_rank is None:
            if self.ocr is not None and (
                self.exit_monitor.counted
                or (snap is not None and self._ocr_is_race_result(snap))
            ):
                pos = self._ocr_get_pos(snap)
                if pos > 0:
                    self._final_rank = pos
            if self._final_rank is None and self._positions:
                self._final_rank = self._positions[-1]

        if self._race_rating is None and self.ocr is not None and (
            self.exit_monitor.counted
            or (snap is not None and self._ocr_is_race_result(snap))
        ):
            rating = self._ocr_get_racescore_rating(snap)
            if isinstance(rating, int) and rating > 0:
                self._race_rating = rating
                logger.info("Get rating from race score rating = %d", rating)

        ended_at = self.clock()
        extra_meta: dict[str, Any] = {}
        if self._final_rank is not None:
            extra_meta["final_pos"] = self._final_rank
        if self._race_rating is not None:
            extra_meta["rating"] = self._race_rating
        if self.touchdriver_toggled:
            extra_meta["touchdriver_toggled"] = True

        result = RaceResult(
            mode=self.config.mode,
            track_key=self.config.track_key,
            track_name_cn=self.config.track_name_cn,
            car_name=self.config.car_name,
            started_at=self.started_at,
            ended_at=ended_at,
            duration_s=max(0.0, ended_at - self.started_at),
            max_progress=max(0, self.tracker.max_progress),
            exit_reason=self.exit_monitor.reason or self.phase,
            counted=self.exit_monitor.counted,
            rank=self._final_rank,
            end_page=self.exit_monitor.page_name,
            route_source=self.route_source,
            unsupported_track=self.unsupported_track,
            dry_run=self.config.dry_run,
            dispatched_actions=self._dispatched_count,
            accepted_progress=self.tracker.accepted_progress,
            scheduled_log=list(self.scheduled_log),
            extra=extra_meta,
        )
        # Expose `final_pos` and `race_rating` attributes alongside `rank` for parity callers
        result.final_pos = self._final_rank  # type: ignore[attr-defined]
        result.race_rating = self._race_rating  # type: ignore[attr-defined]

        if not self._finished:
            self._finished = True
            if self.on_incident is not None and result.exit_reason in (
                "timeout",
                "stuck_before_race",
                "interrupted",
            ):
                self.on_incident(
                    IncidentSnapshot(
                        timestamp=ended_at,
                        reason=f"race_{result.exit_reason}",
                        page_name=result.end_page or "",
                        page_stack=tuple(self.exit_monitor.pages),
                        mode=self.config.mode,
                        track_key=self.config.track_key,
                        progress=result.max_progress,
                        metadata={"duration_s": result.duration_s},
                    )
                )
            if self.stats_store is not None:
                self.stats_store.record_race(result)
                if self._race_rating is not None:
                    self.stats_store.record_event(
                        "race_rating",
                        {
                            "mode": self.config.mode,
                            "rating": self._race_rating,
                            "rank": self._final_rank,
                            "track_key": self.config.track_key,
                            "car_name": self.config.car_name,
                        },
                        timestamp=ended_at,
                    )
        return result

    def cleanup(self) -> None:
        """Clear pending actions and release all controller buttons safely."""
        self.scheduler.clear()
        if self._owns_scheduler:
            self.scheduler.close(clear_pending=True)
        if self.backend is not None and not self.config.dry_run:
            release_all = getattr(self.backend, "release_all", None)
            if callable(release_all):
                try:
                    release_all()
                except Exception:
                    logger.exception("Error releasing backend inputs during RaceRunner cleanup")
