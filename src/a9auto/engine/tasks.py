"""Instance-based task scheduler supporting custom series and interval tasks."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, is_dataclass
from datetime import datetime
from typing import Any

from a9auto.domain.models import TaskSpec
from a9auto.domain.rules import (
    MODE_BOUNTY_RACING,
    MODE_CAR_HUNT,
    MODE_CAREER,
    MODE_CUSTOM_EVENT,
    MODE_GAUNTLET,
    MODE_LEGENDARY_HUNT,
    MODE_MP1,
    MODE_MP2,
    MODE_MP3,
    MODE_RESTART,
    MODE_SHOWROOM,
    MODE_SPECIAL_HUNT,
    MODE_SPOTLIGHT,
)

TASK_FREE_PACK = "免费抽卡"
TASK_GP_PACK = "大奖赛抽卡"
TASK_SPONSOR_PACK = "赞助商包"
TASK_VIP_PACK = "VIP包"
TASK_DAILY_CLAIM = "每日领取"
TASK_RESTART = MODE_RESTART
TASK_GAUNTLET = MODE_GAUNTLET

RUN_BEGIN_ORDER: tuple[str, ...] = (
    MODE_CAR_HUNT,
    MODE_LEGENDARY_HUNT,
    MODE_SPECIAL_HUNT,
    MODE_SHOWROOM,
    MODE_SPOTLIGHT,
    MODE_BOUNTY_RACING,
)

PERIODIC_PACK_ORDER: tuple[str, ...] = (
    TASK_FREE_PACK,
    TASK_GP_PACK,
    TASK_SPONSOR_PACK,
    TASK_VIP_PACK,
    TASK_DAILY_CLAIM,
    TASK_RESTART,
)

PERIODIC_TASK_ORDER: tuple[str, ...] = RUN_BEGIN_ORDER + PERIODIC_PACK_ORDER

MODE_NAMES: frozenset[str] = frozenset(
    (MODE_MP1, MODE_MP2, MODE_MP3, MODE_CUSTOM_EVENT, MODE_CAREER)
)

AUTO_DONE_TASKS: frozenset[str] = frozenset(
    (
        TASK_FREE_PACK,
        TASK_GP_PACK,
        TASK_RESTART,
        "商店通知",
        TASK_DAILY_CLAIM,
        "活动通知",
        TASK_SPONSOR_PACK,
        "奖励包",
        TASK_VIP_PACK,
        TASK_GAUNTLET,
        "定时任务",
    )
)

TASK_DISPATCH_PAGES: frozenset[str] = frozenset(
    (
        "world_series",
        "limited_series",
        "trial_series",
        "carhunt",
        "card_pack",
        "legend_pass",
        "legendary_hunt",
        "daily_events",
        "special_events",
        "multi_player",
        "grand_prix",
        "career",
        "custom_event",
        "career_start_2",
        "career_start_6",
        "special_hunt",
        "special_hunt_start",
        "showroom",
        "showroom_start",
        "game_home",
        "season_series",
        "coop_series",
        "select_car",
        "start_race",
    )
)

FORCE_TASK_DISPATCH_PAGES: frozenset[str] = frozenset(
    (
        "legend_pass",
        "daily_events",
        "special_events",
        "multi_player",
        "career",
        "game_home",
    )
)

VALID_MP3_FALLBACKS: frozenset[str] = frozenset((MODE_MP1, MODE_MP2, MODE_CAREER))

_MODE_TO_ZH: dict[str, str] = {
    "mp1": MODE_MP1,
    MODE_MP1: MODE_MP1,
    "mp2": MODE_MP2,
    MODE_MP2: MODE_MP2,
    "mp3": MODE_MP3,
    MODE_MP3: MODE_MP3,
    "custom": MODE_CUSTOM_EVENT,
    "custom_event": MODE_CUSTOM_EVENT,
    MODE_CUSTOM_EVENT: MODE_CUSTOM_EVENT,
    "career": MODE_CAREER,
    MODE_CAREER: MODE_CAREER,
    "carhunt": MODE_CAR_HUNT,
    "car_hunt": MODE_CAR_HUNT,
    MODE_CAR_HUNT: MODE_CAR_HUNT,
    "special_hunt": MODE_SPECIAL_HUNT,
    MODE_SPECIAL_HUNT: MODE_SPECIAL_HUNT,
    "showroom": MODE_SHOWROOM,
    MODE_SHOWROOM: MODE_SHOWROOM,
    "spotlight": MODE_SPOTLIGHT,
    MODE_SPOTLIGHT: MODE_SPOTLIGHT,
    "free_pack": TASK_FREE_PACK,
    TASK_FREE_PACK: TASK_FREE_PACK,
    "gp_pack": TASK_GP_PACK,
    "prix_pack": TASK_GP_PACK,
    TASK_GP_PACK: TASK_GP_PACK,
    "sponsor_pack": TASK_SPONSOR_PACK,
    "sponsor": TASK_SPONSOR_PACK,
    TASK_SPONSOR_PACK: TASK_SPONSOR_PACK,
    "vip_pack": TASK_VIP_PACK,
    TASK_VIP_PACK: TASK_VIP_PACK,
    "daily_claim": TASK_DAILY_CLAIM,
    "auto_claim": TASK_DAILY_CLAIM,
    TASK_DAILY_CLAIM: TASK_DAILY_CLAIM,
    "restart": TASK_RESTART,
    TASK_RESTART: TASK_RESTART,
    "gauntlet": TASK_GAUNTLET,
    "clash": TASK_GAUNTLET,
    TASK_GAUNTLET: TASK_GAUNTLET,
}

_INTERVAL_KEYS: dict[str, tuple[str, ...]] = {
    MODE_CAR_HUNT: (MODE_CAR_HUNT, "car_hunt_interval_min"),
    MODE_LEGENDARY_HUNT: (MODE_LEGENDARY_HUNT, "legendary_hunt_interval_min"),
    MODE_SPECIAL_HUNT: (MODE_SPECIAL_HUNT, "special_hunt_interval_min"),
    MODE_SHOWROOM: (MODE_SHOWROOM, "showroom_interval_min"),
    MODE_SPOTLIGHT: (MODE_SPOTLIGHT, "spotlight_interval_min"),
    MODE_BOUNTY_RACING: (MODE_BOUNTY_RACING, "bounty_racing_interval_min"),
    TASK_FREE_PACK: (TASK_FREE_PACK, "free_pack_interval_min"),
    TASK_GP_PACK: (TASK_GP_PACK, "gp_pack_interval_min"),
    TASK_SPONSOR_PACK: (TASK_SPONSOR_PACK, "sponsor_pack_interval_min"),
    TASK_VIP_PACK: (TASK_VIP_PACK, "vip_pack_interval_min"),
    TASK_DAILY_CLAIM: (TASK_DAILY_CLAIM, "daily_claim_interval_min"),
    TASK_RESTART: (TASK_RESTART, "restart_interval_min"),
}


def _normalize_mode_zh(value: Any, default: str = MODE_MP2) -> str:
    raw = str(value or "").strip()
    if not raw:
        return default
    return _MODE_TO_ZH.get(raw.lower(), _MODE_TO_ZH.get(raw, raw))


class TaskStatus:
    IDLE = "IDLE"
    RUNNING = "RUNNING"


def parse_custom_tasks(entries: Sequence[str | TaskSpec]) -> list[TaskSpec]:
    """Parse entries like `['重启', 'SHOWROOM-2', '多人二-2']` into TaskSpecs."""
    result: list[TaskSpec] = []
    for entry in entries:
        if isinstance(entry, TaskSpec):
            if not entry.name or entry.count < 1:
                raise ValueError(f"Invalid TaskSpec: {entry!r}")
            result.append(entry)
            continue
        if not isinstance(entry, str):
            raise ValueError(f"Invalid task entry: {entry!r}")
        text = entry.strip()
        if not text:
            raise ValueError(f"Invalid empty task entry: {entry!r}")
        name, sep, count_text = text.rpartition("-")
        if not sep:
            name, count_text = text, "1"
        name = name.strip()
        count_text = count_text.strip()
        if not name or not count_text.isdecimal() or int(count_text) < 1:
            raise ValueError(f"Invalid task entry: {entry!r}")
        result.append(TaskSpec(name=name, count=int(count_text)))
    return result


def _as_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, Mapping):
        return dict(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return dict(obj.to_dict())
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    if hasattr(obj, "__dict__"):
        return dict(vars(obj))
    return {}


def _extract_extra(config: Mapping[str, Any]) -> dict[str, Any]:
    extra = config.get("高级配置")
    if extra is None:
        extra = config.get("extra", {})
    return _as_dict(extra)


def _extract_task_section(config: Mapping[str, Any]) -> dict[str, Any]:
    section = config.get("task")
    if section is None:
        section = config.get("任务", config)
    return _as_dict(section)


class TaskScheduler:
    """Clean instance-based task scheduler (zero global mutable state).

    Supports:
      - `[extra]` / `高级配置` custom task series (`["重启", "SHOWROOM-2", "多人二-2"]`),
        per-task race quotas, cycle time limit (`任务时间上限` / `time_limit_min`),
        and `MP3` exhausted fallback (`多三备选任务` / `mp3_fallback`).
      - Default interval scheduling across `RUN_BEGIN_ORDER` with fallback to
        configured primary mode (`模式` / `mode`, default `多人二`).
    """

    def __init__(
        self,
        config: Any = None,
        *,
        now: float = 0.0,
        wall_clock: Callable[[], datetime] = datetime.now,
    ) -> None:
        self.config: dict[str, Any] = _as_dict(config) if config is not None else {}
        self.started_at: float = float(now)
        self.wall_clock: Callable[[], datetime] = wall_clock
        self.custom_start_time: float = float(now)
        self.custom_task_index: int = 0
        self.custom_race_count: int = 0
        self.total_races: int = 0
        self.current_task: str | None = None
        self.status: str = TaskStatus.IDLE
        self.last_run: dict[str, float] = {}
        self.finished_scheduled_tasks: set[str] = set()
        self._pending_queue: deque[str] = deque()
        self._delayed_tasks: list[tuple[float, str]] = []
        self.task_series: list[TaskSpec] = parse_custom_tasks(self.get_custom_tasks())

    def reload_config(self, config: Any, *, now: float | None = None) -> None:
        """Update scheduler configuration cleanly without sharing globals."""
        self.config = _as_dict(config) if config is not None else {}
        self.task_series = parse_custom_tasks(self.get_custom_tasks())
        self.custom_task_index = 0
        self.custom_race_count = 0
        if now is not None:
            self.custom_start_time = float(now)
            self.started_at = float(now)

    def enqueue_task(
        self,
        task_name: str,
        *,
        delay_s: float = 0.0,
        now: float = 0.0,
    ) -> str:
        """Enqueue a one-shot task immediately or after `delay_s` seconds."""
        norm = _normalize_mode_zh(task_name, task_name)
        if delay_s > 0:
            self._delayed_tasks.append((float(now) + float(delay_s), norm))
        elif norm not in self._pending_queue:
            self._pending_queue.append(norm)
        return norm

    def _flush_due_delayed_tasks(self, now: float) -> None:
        if not self._delayed_tasks:
            return
        remaining: list[tuple[float, str]] = []
        for due_at, name in self._delayed_tasks:
            if float(now) >= due_at:
                if name not in self._pending_queue:
                    self._pending_queue.append(name)
            else:
                remaining.append((due_at, name))
        self._delayed_tasks = remaining

    @staticmethod
    def _clash_date_key(dt: datetime) -> str:
        return f"{dt.year}-{dt.month:02d}-{dt.day:02d}:{TASK_GAUNTLET}"

    def is_clash_enabled(self) -> bool:
        settings = _extract_task_section(self.config)
        val = settings.get("clash_enabled", settings.get(TASK_GAUNTLET, False))
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return val > 0
        return str(val).strip().lower() in {"1", "true", "yes", "on", "启用"}

    def is_clash_due(self, *, dt: datetime | None = None) -> bool:
        """Return True on Thursday >= 17:55 (until 18:05) once per day when clash is enabled."""
        if not self.is_clash_enabled():
            return False
        current = dt if dt is not None else self.wall_clock()
        if current.weekday() != 3:  # Thursday (Mon=0 .. Sun=6)
            return False
        in_window = (current.hour == 17 and current.minute >= 55) or (
            current.hour == 18 and current.minute <= 5
        )
        if not in_window:
            return False
        return self._clash_date_key(current) not in self.finished_scheduled_tasks

    def _get_interval_minutes(
        self,
        candidate: str,
        settings: Mapping[str, Any],
        intervals: Mapping[str, Any],
    ) -> float:
        raw: Any = 0
        for key_name in _INTERVAL_KEYS.get(candidate, (candidate,)):
            if key_name in settings and settings[key_name] is not None:
                raw = settings[key_name]
                break
            if key_name in intervals and intervals[key_name] is not None:
                raw = intervals[key_name]
                break
        if isinstance(raw, bool):
            return 0.0
        try:
            minutes = float(raw)
        except (TypeError, ValueError):
            return 0.0
        return minutes if minutes > 0 else 0.0

    def _is_periodic_due(
        self,
        candidate: str,
        interval_min: float,
        now: float,
    ) -> bool:
        if interval_min <= 0:
            return False
        last = self.last_run.get(candidate)
        if candidate in RUN_BEGIN_ORDER:
            # Event tasks run immediately at startup (`last is None`) and every `interval_min` after
            return last is None or (float(now) - last) >= interval_min * 60.0
        # Pack claims & periodic restart run on their configured interval from `started_at` / `last_run`
        anchor = self.started_at if last is None else last
        return (float(now) - anchor) >= interval_min * 60.0

    def _next_periodic_task(
        self,
        now: float,
        *,
        dt: datetime | None = None,
    ) -> str | None:
        if self.is_clash_due(dt=dt):
            return TASK_GAUNTLET
        settings = _extract_task_section(self.config)
        intervals = _as_dict(settings.get("intervals", {}))
        for candidate in PERIODIC_TASK_ORDER:
            interval_min = self._get_interval_minutes(candidate, settings, intervals)
            if self._is_periodic_due(candidate, interval_min, now):
                return candidate
        return None

    def is_custom_dispatch(self) -> bool:
        extra = _extract_extra(self.config)
        enabled = extra.get("是否启用", extra.get("enabled", extra.get("custom_enabled", False)))
        series = extra.get(
            "任务调度",
            extra.get(
                "task_schedule",
                extra.get("task_series", extra.get("custom_tasks", [])),
            ),
        )
        return bool(enabled and series)

    def get_custom_tasks(self) -> list[str | TaskSpec]:
        if not self.is_custom_dispatch():
            return []
        extra = _extract_extra(self.config)
        series = extra.get(
            "任务调度",
            extra.get(
                "task_schedule",
                extra.get("task_series", extra.get("custom_tasks", [])),
            ),
        )
        return list(series or [])

    def current_custom_task_count(self) -> int:
        if not self.task_series:
            return 0
        return self.task_series[self.custom_task_index].count

    def _custom_time_limit_seconds(self) -> float:
        extra = _extract_extra(self.config)
        raw = extra.get("任务时间上限", extra.get("time_limit_min", 0)) or 0
        try:
            minutes = float(raw)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, minutes * 60.0)

    def next_custom_task(self, now: float = 0.0) -> str | None:
        if not self.task_series:
            return None
        self.custom_task_index += 1
        if self.custom_task_index >= len(self.task_series):
            self.custom_task_index = 0
            self.custom_start_time = float(now)
        self.custom_race_count = 0
        self.status = TaskStatus.IDLE
        self.current_task = None
        return self.task_series[self.custom_task_index].name

    def is_custom_finished(self, now: float) -> bool:
        if not self.task_series:
            return True
        quota = self.current_custom_task_count()
        if self.custom_race_count < quota:
            return False
        limit_s = self._custom_time_limit_seconds()
        if self.custom_task_index == len(self.task_series) - 1 and limit_s > 0:
            return (float(now) - self.custom_start_time) >= limit_s
        return True

    def record_race(self, now: float = 0.0) -> None:
        """Increment race counter for current task and advance custom series if finished."""
        self.total_races += 1
        self.custom_race_count += 1
        if self.is_custom_dispatch() and self.is_custom_finished(now):
            self.next_custom_task(now)

    def mark_task_done(
        self,
        task_name: str | None = None,
        *,
        now: float = 0.0,
        dt: datetime | None = None,
    ) -> None:
        """Mark the active (or specified) task done, updating interval & clash timestamps."""
        name = (
            _normalize_mode_zh(task_name, task_name)
            if task_name
            else self.current_task
        )
        if name:
            self.last_run[name] = float(now)
            if name == TASK_GAUNTLET:
                current = dt if dt is not None else self.wall_clock()
                self.finished_scheduled_tasks.add(self._clash_date_key(current))
        if self.is_custom_dispatch() and self.task_series:
            if name in AUTO_DONE_TASKS:
                self.custom_race_count += 1
            if self.is_custom_finished(now):
                self.next_custom_task(now)
        if task_name is None or name == self.current_task:
            self.current_task = None
            self.status = TaskStatus.IDLE

    def set_done(self, now: float = 0.0, *, dt: datetime | None = None) -> None:
        """Mark the current task done and update last-run timestamps & custom series."""
        self.mark_task_done(None, now=now, dt=dt)

    def custom_dispatch(self, now: float = 0.0) -> str | None:
        _ = now
        if not self.task_series:
            return None
        return self.task_series[self.custom_task_index].name

    def get_pending_task(
        self,
        now: float = 0.0,
        *,
        dt: datetime | None = None,
    ) -> str | None:
        """Peek the next due queued, custom, clash, or periodic task (or None if only primary mode)."""
        self._flush_due_delayed_tasks(now)
        if self._pending_queue:
            return self._pending_queue[0]
        if self.is_custom_dispatch():
            return self.custom_dispatch(now)
        return self._next_periodic_task(now, dt=dt)

    def dispatch(self, now: float = 0.0, *, dt: datetime | None = None) -> str:
        """Select or return the currently active task name."""
        if self.current_task is not None:
            return self.current_task

        self._flush_due_delayed_tasks(now)
        if self._pending_queue:
            name: str | None = self._pending_queue.popleft()
        elif self.is_custom_dispatch():
            name = self.custom_dispatch(now)
        else:
            name = self._next_periodic_task(now, dt=dt)
            if name is None:
                settings = _extract_task_section(self.config)
                raw_mode = settings.get("模式", settings.get("mode", MODE_MP2))
                name = _normalize_mode_zh(raw_mode, MODE_MP2)

        self.current_task = name or MODE_MP2
        self.status = TaskStatus.RUNNING
        return self.current_task

    # Compatibility alias
    task_dispatch = dispatch

    def mp3_exhausted(
        self,
        *,
        now: float | None = None,
        reenqueue_delay_s: float = 0.0,
    ) -> str:
        """Switch to configured MP3 fallback task (constrained to MP1 / MP2 / Career)."""
        extra = _extract_extra(self.config)
        raw_candidate = extra.get(
            "多三备选任务",
            extra.get("mp3_fallback_mode", extra.get("mp3_fallback", MODE_MP2)),
        )
        candidate = _normalize_mode_zh(raw_candidate, MODE_MP2)
        if candidate not in VALID_MP3_FALLBACKS:
            candidate = MODE_MP2
        if reenqueue_delay_s > 0 and now is not None:
            self.enqueue_task(MODE_MP3, delay_s=reenqueue_delay_s, now=now)
        self.current_task = str(candidate)
        self.status = TaskStatus.RUNNING
        return self.current_task

    def status_snapshot(
        self,
        now: float = 0.0,
        *,
        dt: datetime | None = None,
    ) -> dict[str, Any]:
        return {
            "status": self.status,
            "current_task": self.current_task,
            "pending_task": self.get_pending_task(now, dt=dt),
            "queued_tasks": list(self._pending_queue),
            "clash_due": self.is_clash_due(dt=dt),
            "custom_dispatch": self.is_custom_dispatch(),
            "custom_task_index": self.custom_task_index,
            "custom_race_count": self.custom_race_count,
            "custom_task_quota": self.current_custom_task_count(),
            "total_races": self.total_races,
            "task_series": [
                {"name": spec.name, "count": spec.count} for spec in self.task_series
            ],
            "elapsed_custom_cycle_s": max(0.0, float(now) - self.custom_start_time),
            "last_run": dict(self.last_run),
            "finished_scheduled_tasks": sorted(self.finished_scheduled_tasks),
        }
