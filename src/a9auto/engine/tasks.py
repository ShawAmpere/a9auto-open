"""Instance-based task scheduler supporting custom series and interval tasks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, is_dataclass
from typing import Any

from a9auto.domain.models import TaskSpec
from a9auto.domain.rules import (
    MODE_BOUNTY_RACING,
    MODE_CAR_HUNT,
    MODE_CAREER,
    MODE_CUSTOM_EVENT,
    MODE_LEGENDARY_HUNT,
    MODE_MP1,
    MODE_MP2,
    MODE_MP3,
    MODE_SHOWROOM,
    MODE_SPECIAL_HUNT,
    MODE_SPOTLIGHT,
)

RUN_BEGIN_ORDER: tuple[str, ...] = (
    MODE_CAR_HUNT,
    MODE_LEGENDARY_HUNT,
    MODE_SPECIAL_HUNT,
    MODE_SHOWROOM,
    MODE_SPOTLIGHT,
    MODE_BOUNTY_RACING,
)

MODE_NAMES: frozenset[str] = frozenset(
    (MODE_MP1, MODE_MP2, MODE_MP3, MODE_CUSTOM_EVENT, MODE_CAREER)
)

AUTO_DONE_TASKS: frozenset[str] = frozenset(
    (
        "免费抽卡",
        "大奖赛抽卡",
        "重启",
        "商店通知",
        "每日领取",
        "活动通知",
        "赞助商包",
        "奖励包",
        "VIP包",
        "擂台",
        "定时任务",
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
    MODE_CUSTOM_EVENT: MODE_CUSTOM_EVENT,
    "career": MODE_CAREER,
    MODE_CAREER: MODE_CAREER,
}

_INTERVAL_KEYS: dict[str, tuple[str, ...]] = {
    MODE_CAR_HUNT: (MODE_CAR_HUNT, "car_hunt_interval_min"),
    MODE_LEGENDARY_HUNT: (MODE_LEGENDARY_HUNT, "legendary_hunt_interval_min"),
    MODE_SPECIAL_HUNT: (MODE_SPECIAL_HUNT, "special_hunt_interval_min"),
    MODE_SHOWROOM: (MODE_SHOWROOM, "showroom_interval_min"),
    MODE_SPOTLIGHT: (MODE_SPOTLIGHT, "spotlight_interval_min"),
    MODE_BOUNTY_RACING: (MODE_BOUNTY_RACING, "bounty_racing_interval_min"),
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

    def __init__(self, config: Any = None, *, now: float = 0.0) -> None:
        self.config: dict[str, Any] = _as_dict(config) if config is not None else {}
        self.custom_start_time: float = float(now)
        self.custom_task_index: int = 0
        self.custom_race_count: int = 0
        self.current_task: str | None = None
        self.status: str = TaskStatus.IDLE
        self.last_run: dict[str, float] = {}
        self.task_series: list[TaskSpec] = parse_custom_tasks(self.get_custom_tasks())

    def reload_config(self, config: Any, *, now: float | None = None) -> None:
        """Update scheduler configuration cleanly without sharing globals."""
        self.config = _as_dict(config) if config is not None else {}
        self.task_series = parse_custom_tasks(self.get_custom_tasks())
        self.custom_task_index = 0
        self.custom_race_count = 0
        if now is not None:
            self.custom_start_time = float(now)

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

    def record_race(self, now: float) -> None:
        """Increment race counter for current task and advance custom series if finished."""
        self.custom_race_count += 1
        if self.is_custom_dispatch() and self.is_custom_finished(now):
            self.next_custom_task(now)

    def set_done(self, now: float = 0.0) -> None:
        """Mark the current task done and update last-run timestamps & custom series."""
        name = self.current_task
        if name:
            self.last_run[name] = float(now)
        if self.is_custom_dispatch() and self.task_series:
            if name in AUTO_DONE_TASKS:
                self.custom_race_count += 1
            if self.is_custom_finished(now):
                self.next_custom_task(now)
        self.current_task = None
        self.status = TaskStatus.IDLE

    def custom_dispatch(self, now: float) -> str | None:
        if not self.task_series:
            return None
        return self.task_series[self.custom_task_index].name

    def dispatch(self, now: float) -> str:
        """Select or return the currently active task name."""
        if self.current_task is not None:
            return self.current_task

        if self.is_custom_dispatch():
            name = self.custom_dispatch(now)
        else:
            settings = _extract_task_section(self.config)
            intervals = _as_dict(settings.get("intervals", {}))
            name = None
            for candidate in RUN_BEGIN_ORDER:
                interval: Any = 0
                for key_name in _INTERVAL_KEYS.get(candidate, (candidate,)):
                    if key_name in settings and settings[key_name] is not None:
                        interval = settings[key_name]
                        break
                    if key_name in intervals and intervals[key_name] is not None:
                        interval = intervals[key_name]
                        break
                if isinstance(interval, (int, float)) and interval > 0:
                    last = self.last_run.get(candidate)
                    if last is None or (float(now) - last) >= float(interval) * 60.0:
                        name = candidate
                        break
            if name is None:
                raw_mode = settings.get("模式", settings.get("mode", MODE_MP2))
                name = _normalize_mode_zh(raw_mode, MODE_MP2)

        self.current_task = name or MODE_MP2
        self.status = TaskStatus.RUNNING
        return self.current_task

    # Compatibility alias
    task_dispatch = dispatch

    def mp3_exhausted(self) -> str:
        """Switch to configured MP3 fallback task (constrained to MP1 / MP2 / Career)."""
        extra = _extract_extra(self.config)
        raw_candidate = extra.get(
            "多三备选任务",
            extra.get("mp3_fallback_mode", extra.get("mp3_fallback", MODE_MP2)),
        )
        candidate = _normalize_mode_zh(raw_candidate, MODE_MP2)
        if candidate not in VALID_MP3_FALLBACKS:
            candidate = MODE_MP2
        self.current_task = str(candidate)
        self.status = TaskStatus.RUNNING
        return self.current_task

    def status_snapshot(self, now: float = 0.0) -> dict[str, Any]:
        return {
            "status": self.status,
            "current_task": self.current_task,
            "custom_dispatch": self.is_custom_dispatch(),
            "custom_task_index": self.custom_task_index,
            "custom_race_count": self.custom_race_count,
            "custom_task_quota": self.current_custom_task_count(),
            "task_series": [
                {"name": spec.name, "count": spec.count} for spec in self.task_series
            ],
            "elapsed_custom_cycle_s": max(0.0, float(now) - self.custom_start_time),
            "last_run": dict(self.last_run),
        }
