"""Core domain models and integration protocols for a9auto-open."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence, runtime_checkable


@dataclass(frozen=True)
class ActionEvent:
    """Single race navigation action bound to a progress checkpoint."""

    progress: int
    action: str
    duration: float = 0.0
    delay: float = 0.0

    def to_tuple(self) -> tuple[int, str, float, float]:
        return (self.progress, self.action, self.duration, self.delay)

    @classmethod
    def from_tuple(cls, row: Sequence[Any]) -> ActionEvent:
        if len(row) != 4:
            raise ValueError(f"Expected 4-element action tuple, got {row!r}")
        return cls(
            progress=int(row[0]),
            action=str(row[1]),
            duration=float(row[2]),
            delay=float(row[3]),
        )


@dataclass(frozen=True)
class TrackMeta:
    """Static metadata for a recognized track."""

    tracken: str
    trackcn: str
    location: str = ""
    track_lite: str = ""
    length: int = 0
    aliases: tuple[str, ...] = ()

    @property
    def display_name(self) -> str:
        return self.trackcn or self.tracken

    @property
    def match_token(self) -> str:
        return self.track_lite or self.trackcn


@dataclass(frozen=True)
class TrackRoute:
    """Resolved navigation route for a track or mode."""

    key: str
    actions: tuple[ActionEvent, ...] = ()
    source: str = ""
    need_improve: bool = False
    progress_unit: str = "percent"
    trackcn: str = ""
    raw_actions: dict[str, list[Any]] = field(default_factory=dict)
    metadata: TrackMeta | None = None

    @property
    def name(self) -> str:
        return self.key

    def effective_actions(self, force_improve: bool = False) -> list[ActionEvent]:
        from .rules import insert_yy2_rules

        base = list(self.actions)
        if self.need_improve or force_improve:
            return insert_yy2_rules(base)
        return base

    @property
    def max_progress(self) -> int:
        return max((e.progress for e in self.actions), default=99)


@dataclass
class RaceConfig:
    """Configuration controlling a single RaceRunner execution."""

    mode: str = "多人二"
    track_key: str = ""
    track_name_cn: str = ""
    car_name: str = ""
    force_improve: bool = False
    dry_run: bool = False
    distance_mode: bool | None = None
    # Anti-spike progress filter settings
    anti_spike_enabled: bool = True
    max_jump_per_sec: float = 24.0
    anti_spike_max_jump: int = 12
    anti_spike_min_dt: float = 0.5
    anti_spike_confirm_frames: int = 2
    # Small-gap catch-up window settings
    catchup_window: int = 2
    catchup_actions: tuple[str, ...] | None = None
    # Exit & timing parameters
    exit_check_after_s: float = 60.0
    hard_timeout_s: float = 300.0
    loop_interval_s: float = 0.2
    no_progress_sleep_s: float = 0.1
    spotlight_distance_interval_s: float = 1.0
    spotlight_miss_interval_s: float = 0.1
    showroom_feature: str = ""
    showroom_stage: int | None = None


@dataclass
class RaceResult:
    """Outcome summary of a single race run."""

    mode: str
    track_key: str
    track_name_cn: str
    car_name: str = ""
    started_at: float = 0.0
    ended_at: float = 0.0
    duration_s: float = 0.0
    max_progress: int = 0
    exit_reason: str = ""
    counted: bool = False
    rank: int | None = None
    end_page: str | None = None
    route_source: str = ""
    unsupported_track: bool = False
    dry_run: bool = False
    dispatched_actions: int = 0
    accepted_progress: list[int] = field(default_factory=list)
    scheduled_log: list[dict[str, Any]] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "track_key": self.track_key,
            "track_name_cn": self.track_name_cn,
            "car_name": self.car_name,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_s": round(self.duration_s, 3),
            "max_progress": self.max_progress,
            "exit_reason": self.exit_reason,
            "counted": self.counted,
            "rank": self.rank,
            "end_page": self.end_page,
            "route_source": self.route_source,
            "unsupported_track": self.unsupported_track,
            "dry_run": self.dry_run,
            "dispatched_actions": self.dispatched_actions,
            "accepted_progress": list(self.accepted_progress),
            "extra": dict(self.extra),
        }


@dataclass(frozen=True)
class PageSpec:
    """Declarative page specification loaded from data/rules/pages.yaml."""

    name: str
    class_name: str = ""
    doc: str = ""
    feature: str = ""
    feature_zh: str = ""
    part_match: bool = False
    hot_page: bool = False
    next_page: tuple[str, ...] = ()
    host_page: bool = False
    page_instance: bool = False
    action: str = ""
    args: tuple[Any, ...] = ()
    dynamic_feature: str = ""
    native_overrides: tuple[str, ...] = ()


@dataclass
class PageMatch:
    """Result of evaluating PageFSM against a frame/OCR text."""

    name: str
    spec: PageSpec
    weight: int
    verified: bool = True
    text: str = ""
    timestamp: float = 0.0
    has_next: bool = False
    previous_page: str | None = None


@dataclass(frozen=True)
class TaskSpec:
    """Single task entry in a custom task schedule (e.g. SHOWROOM-2)."""

    name: str
    count: int = 1


@dataclass
class IncidentSnapshot:
    """Diagnostic snapshot captured on anomalies, timeouts, or unrecognized pages."""

    timestamp: float
    reason: str
    page_name: str = ""
    page_stack: tuple[str, ...] = ()
    ocr_text: str = ""
    mode: str = ""
    track_key: str = ""
    progress: int = -1
    metadata: dict[str, Any] = field(default_factory=dict)
    screenshot_path: str | None = None
    json_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "reason": self.reason,
            "page_name": self.page_name,
            "page_stack": list(self.page_stack),
            "ocr_text": self.ocr_text,
            "mode": self.mode,
            "track_key": self.track_key,
            "progress": self.progress,
            "metadata": dict(self.metadata),
            "screenshot_path": self.screenshot_path,
            "json_path": self.json_path,
        }


@runtime_checkable
class FrameSnapshotProtocol(Protocol):
    """Minimal frame snapshot contract shared with capture/vision."""

    width: int
    height: int
    timestamp: float

    def crop_1080p(self, rect: tuple[int, int, int, int]) -> Any: ...


@runtime_checkable
class InputBackendProtocol(Protocol):
    """Minimal PC input backend contract shared with input module."""

    def press(self, button: str) -> Any: ...
    def release(self, button: str) -> Any: ...
    def press_group(
        self,
        buttons: Sequence[str],
        hold_s: float = 0.13,
        gap_s: float = 0.1,
    ) -> Any: ...
    def release_all(self) -> Any: ...
    def close(self) -> Any: ...


@runtime_checkable
class OcrEngineProtocol(Protocol):
    """Minimal OCR contract shared with vision module."""

    def get_progress(
        self, snapshot: Any = None, *, mode: str | None = None
    ) -> tuple[int, float]: ...
    def get_distance(self, snapshot: Any = None) -> tuple[int, float]: ...
