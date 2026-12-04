"""Typed configuration models, YAML loader, and legacy TOML migration.

No global mutable configuration dictionaries are used anywhere in this module;
every consumer receives an explicit ``AppConfig`` instance.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
import re
import sys
import tomllib
from typing import Any

_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_TOML_ASSIGN_RE = re.compile(r'^(\s*)([^#\[\]"=\n]+?)(\s*=.*)$')


def parse_legacy_toml(text: str) -> dict[str, Any]:
    """Parse legacy ``config.toml`` text, normalizing unquoted non-ASCII keys for strict TOML 1.0."""
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        normalized_lines: list[str] = []
        for line in text.splitlines():
            match = _TOML_ASSIGN_RE.match(line)
            if match:
                indent, raw_key, rest = match.groups()
                key = raw_key.strip()
                if key and not _BARE_TOML_KEY_RE.match(key):
                    escaped = key.replace("\\", "\\\\").replace('"', '\\"')
                    line = f'{indent}"{escaped}"{rest}'
            normalized_lines.append(line)
        return tomllib.loads("\n".join(normalized_lines))

WINDOW_PRESETS: dict[str, tuple[int, int]] = {
    "1280x720": (1280, 720),
    "1600x900": (1600, 900),
    "1920x1080": (1920, 1080),
}

MODE_ALIASES: dict[str, str] = {
    "mp1": "mp1",
    "多人一": "mp1",
    "mp2": "mp2",
    "多人二": "mp2",
    "mp3": "mp3",
    "多人三": "mp3",
    "custom": "custom",
    "自定义": "custom",
    "career": "career",
    "生涯": "career",
}

EVENT_TYPE_ALIASES: dict[str, str] = {
    "daily": "daily",
    "每日": "daily",
    "special": "special",
    "特殊": "special",
}


def normalize_mode(value: str, default: str = "mp2") -> str:
    key = str(value or "").strip().lower()
    if key in MODE_ALIASES:
        return MODE_ALIASES[key]
    raw = str(value or "").strip()
    return MODE_ALIASES.get(raw, default)


def normalize_event_type(value: str, default: str = "daily") -> str:
    raw = str(value or "").strip()
    return EVENT_TYPE_ALIASES.get(raw.lower(), EVENT_TYPE_ALIASES.get(raw, default))


def parse_feature_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in re.split(r"[,，\n]", value) if item.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def parse_garage_positions(value: Any) -> list[tuple[int, int]]:
    if not value:
        return []
    result: list[tuple[int, int]] = []
    for item in value:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            result.append((int(item[0]), int(item[1])))
    return result


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "启用"}:
        return True
    if text in {"0", "false", "no", "off", "禁用", ""}:
        return False
    return default


def _as_int(value: Any, default: int = 0) -> int:
    if value is None or value == "":
        return default
    return int(value)


def _as_float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    return float(value)


@dataclass
class RuntimeConfig:
    dry_run: bool = False
    kill_switch_hotkey: str = "F12"
    log_level: str = "INFO"
    data_dir: str = "data"
    logs_dir: str = "logs"
    web_host: str = "127.0.0.1"
    web_port: int = 8765


@dataclass
class WindowConfig:
    title_keywords: list[str] = field(default_factory=lambda: ["Asphalt", "狂野飙车"])
    lock_resize: bool = False
    resize_preset: str = "1920x1080"
    focus_guard: bool = True
    black_screen_timeout_s: int = 30
    restart_wait_s: int = 10
    custom_launch_path: str = ""

    @property
    def preset_dimensions(self) -> tuple[int, int]:
        return WINDOW_PRESETS.get(self.resize_preset, WINDOW_PRESETS["1920x1080"])


@dataclass
class SafetyConfig:
    spend_guard_enabled: bool = True
    allow_premium_spend: bool = False
    max_premium_spends_per_session: int = 0


@dataclass
class RaceSettings:
    anti_spike_max_jump_per_sec: float = 24.0
    anti_spike_confirm_frames: int = 2
    catchup_enabled: bool = True
    catchup_max_gap: int = 2
    progress_stall_exit_s: int = 60
    max_race_duration_s: int = 300


@dataclass
class TaskConfig:
    mode: str = "mp2"
    car_hunt_interval_min: int = 61
    special_hunt_interval_min: int = 0
    showroom_interval_min: int = 61
    spotlight_interval_min: int = 0
    bounty_racing_interval_min: int = 0
    free_pack_interval_min: int = 182
    gp_pack_interval_min: int = 242
    sponsor_pack_interval_min: int = 182
    vip_pack_interval_min: int = 182
    daily_claim_interval_min: int = 182
    restart_interval_min: int = 0
    clash_enabled: bool = False


@dataclass
class ExtraConfig:
    enabled: bool = False
    task_schedule: list[str] = field(
        default_factory=lambda: ["重启", "SHOWROOM-2", "多人二-2"]
    )
    time_limit_min: int = 0
    credit_claim_threshold: int = 0
    showroom_stage_lock: int = 0
    mp3_fallback_mode: str = "mp2"
    kicked_pause_min: int = 0


@dataclass
class Mp1Config:
    car_features: list[str] = field(
        default_factory=lambda: [
            "IMOLA", "TEAM", "STRA", "SC20", "APE", "VICTOR", "SVJ", "AVEN",
            "ONYX", "DEN", "EVO", "INVEN", "VANT", "IE", "PANA", "599", "HUSS",
            "CLK", "NSX", "H2", "ACR", "SAG", "004", "CONT", "BEAST",
        ]
    )


@dataclass
class Mp2Config:
    slipstream_mode: bool = True
    car_features: list[str] = field(
        default_factory=lambda: ["370ZNIS", "INDIV", "VIPER", "H2S"]
    )


@dataclass
class Mp3Config:
    garage_positions: list[tuple[int, int]] = field(
        default_factory=lambda: [(1, 1), (1, 2), (1, 3), (2, 1), (2, 2)]
    )
    free_refuel: bool = False


@dataclass
class CarHuntConfig:
    use_blue_tokens: bool = False
    free_refuel: bool = False
    free_ticket_refill: bool = True
    page_feature: str = "EAR"
    car_features: list[str] = field(
        default_factory=lambda: ["370ZNIS", "INDIV", "VIPER", "H2S"]
    )
    track_name: str = ""


@dataclass
class SpecialHuntConfig:
    stage: int = 6
    use_blue_tokens: bool = False
    free_ticket_refill: bool = True
    page_feature: str = ""
    track_name: str = ""


@dataclass
class SpotlightConfig:
    stage: int = 1
    free_ticket_refill: bool = True
    garage_positions: list[tuple[int, int]] = field(default_factory=lambda: [(1, 3)])
    page_feature: str = ""


@dataclass
class ShowroomConfig:
    stage: int = 1
    free_refuel: bool = True
    free_ticket_refill: bool = True
    garage_positions: list[tuple[int, int]] = field(default_factory=list)


@dataclass
class CareerConfig:
    chapter_position: int = 6
    car_features: list[str] = field(
        default_factory=lambda: ["370ZNIS", "INDIV", "VIPER", "H2S"]
    )


@dataclass
class CustomTaskConfig:
    position: int = 1
    event_type: str = "daily"
    page_feature: str = ""
    car_features: list[str] = field(
        default_factory=lambda: ["370ZNIS", "INDIV", "VIPER", "H2S"]
    )
    track_name: str = ""


@dataclass
class AppConfig:
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    window: WindowConfig = field(default_factory=WindowConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    race: RaceSettings = field(default_factory=RaceSettings)
    task: TaskConfig = field(default_factory=TaskConfig)
    extra: ExtraConfig = field(default_factory=ExtraConfig)
    mp1: Mp1Config = field(default_factory=Mp1Config)
    mp2: Mp2Config = field(default_factory=Mp2Config)
    mp3: Mp3Config = field(default_factory=Mp3Config)
    carhunt: CarHuntConfig = field(default_factory=CarHuntConfig)
    special_hunt: SpecialHuntConfig = field(default_factory=SpecialHuntConfig)
    spotlight: SpotlightConfig = field(default_factory=SpotlightConfig)
    showroom: ShowroomConfig = field(default_factory=ShowroomConfig)
    career: CareerConfig = field(default_factory=CareerConfig)
    custom: CustomTaskConfig = field(default_factory=CustomTaskConfig)

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        for sec in ("mp3", "spotlight", "showroom"):
            raw[sec]["garage_positions"] = [
                [int(r), int(c)] for r, c in raw[sec]["garage_positions"]
            ]
        return raw

    def resolve_data_dir(self, base_dir: Path | None = None) -> Path:
        candidate = Path(self.runtime.data_dir)
        if candidate.is_absolute():
            return candidate
        root = base_dir or resolve_project_root()
        return (root / candidate).resolve()

    def resolve_logs_dir(self, base_dir: Path | None = None) -> Path:
        candidate = Path(self.runtime.logs_dir)
        if candidate.is_absolute():
            return candidate
        root = base_dir or resolve_project_root()
        return (root / candidate).resolve()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AppConfig:
        cfg = cls()
        if not isinstance(data, dict):
            return cfg

        rt = data.get("runtime", {}) or {}
        cfg.runtime = RuntimeConfig(
            dry_run=_as_bool(rt.get("dry_run"), cfg.runtime.dry_run),
            kill_switch_hotkey=str(rt.get("kill_switch_hotkey", cfg.runtime.kill_switch_hotkey)),
            log_level=str(rt.get("log_level", cfg.runtime.log_level)).upper(),
            data_dir=str(rt.get("data_dir", cfg.runtime.data_dir)),
            logs_dir=str(rt.get("logs_dir", cfg.runtime.logs_dir)),
            web_host=str(rt.get("web_host", cfg.runtime.web_host)),
            web_port=_as_int(rt.get("web_port"), cfg.runtime.web_port),
        )

        win = data.get("window", {}) or {}
        preset = str(win.get("resize_preset", cfg.window.resize_preset))
        if preset not in WINDOW_PRESETS:
            preset = cfg.window.resize_preset
        keywords = win.get("title_keywords", cfg.window.title_keywords)
        if isinstance(keywords, str):
            keywords = [k.strip() for k in keywords.split(",") if k.strip()]
        cfg.window = WindowConfig(
            title_keywords=list(keywords) if keywords else list(cfg.window.title_keywords),
            lock_resize=_as_bool(win.get("lock_resize"), cfg.window.lock_resize),
            resize_preset=preset,
            focus_guard=_as_bool(win.get("focus_guard"), cfg.window.focus_guard),
            black_screen_timeout_s=max(
                1, _as_int(win.get("black_screen_timeout_s"), cfg.window.black_screen_timeout_s)
            ),
            restart_wait_s=max(0, _as_int(win.get("restart_wait_s"), cfg.window.restart_wait_s)),
            custom_launch_path=str(win.get("custom_launch_path", cfg.window.custom_launch_path)),
        )

        saf = data.get("safety", {}) or {}
        cfg.safety = SafetyConfig(
            spend_guard_enabled=_as_bool(
                saf.get("spend_guard_enabled"), cfg.safety.spend_guard_enabled
            ),
            allow_premium_spend=_as_bool(
                saf.get("allow_premium_spend"), cfg.safety.allow_premium_spend
            ),
            max_premium_spends_per_session=max(
                0,
                _as_int(
                    saf.get("max_premium_spends_per_session"),
                    cfg.safety.max_premium_spends_per_session,
                ),
            ),
        )

        race = data.get("race", {}) or {}
        cfg.race = RaceSettings(
            anti_spike_max_jump_per_sec=_as_float(
                race.get("anti_spike_max_jump_per_sec"), cfg.race.anti_spike_max_jump_per_sec
            ),
            anti_spike_confirm_frames=max(
                1, _as_int(race.get("anti_spike_confirm_frames"), cfg.race.anti_spike_confirm_frames)
            ),
            catchup_enabled=_as_bool(race.get("catchup_enabled"), cfg.race.catchup_enabled),
            catchup_max_gap=max(0, _as_int(race.get("catchup_max_gap"), cfg.race.catchup_max_gap)),
            progress_stall_exit_s=max(
                10, _as_int(race.get("progress_stall_exit_s"), cfg.race.progress_stall_exit_s)
            ),
            max_race_duration_s=max(
                30, _as_int(race.get("max_race_duration_s"), cfg.race.max_race_duration_s)
            ),
        )

        task = data.get("task", {}) or {}
        cfg.task = TaskConfig(
            mode=normalize_mode(task.get("mode", cfg.task.mode)),
            car_hunt_interval_min=_as_int(
                task.get("car_hunt_interval_min"), cfg.task.car_hunt_interval_min
            ),
            special_hunt_interval_min=_as_int(
                task.get("special_hunt_interval_min"), cfg.task.special_hunt_interval_min
            ),
            showroom_interval_min=_as_int(
                task.get("showroom_interval_min"), cfg.task.showroom_interval_min
            ),
            spotlight_interval_min=_as_int(
                task.get("spotlight_interval_min"), cfg.task.spotlight_interval_min
            ),
            bounty_racing_interval_min=_as_int(
                task.get("bounty_racing_interval_min"), cfg.task.bounty_racing_interval_min
            ),
            free_pack_interval_min=_as_int(
                task.get("free_pack_interval_min"), cfg.task.free_pack_interval_min
            ),
            gp_pack_interval_min=_as_int(
                task.get("gp_pack_interval_min"), cfg.task.gp_pack_interval_min
            ),
            sponsor_pack_interval_min=_as_int(
                task.get("sponsor_pack_interval_min"), cfg.task.sponsor_pack_interval_min
            ),
            vip_pack_interval_min=_as_int(
                task.get("vip_pack_interval_min"), cfg.task.vip_pack_interval_min
            ),
            daily_claim_interval_min=_as_int(
                task.get("daily_claim_interval_min"), cfg.task.daily_claim_interval_min
            ),
            restart_interval_min=_as_int(
                task.get("restart_interval_min"), cfg.task.restart_interval_min
            ),
            clash_enabled=_as_bool(task.get("clash_enabled"), cfg.task.clash_enabled),
        )

        extra = data.get("extra", {}) or {}
        schedule = extra.get("task_schedule", cfg.extra.task_schedule)
        if isinstance(schedule, str):
            parsed_schedule = [x.strip() for x in re.split(r"[,，\n]", schedule) if x.strip()]
        elif isinstance(schedule, list):
            parsed_schedule = [str(x).strip() for x in schedule if str(x).strip()]
        else:
            parsed_schedule = list(cfg.extra.task_schedule)
        cfg.extra = ExtraConfig(
            enabled=_as_bool(extra.get("enabled"), cfg.extra.enabled),
            task_schedule=parsed_schedule,
            time_limit_min=_as_int(extra.get("time_limit_min"), cfg.extra.time_limit_min),
            credit_claim_threshold=_as_int(
                extra.get("credit_claim_threshold"), cfg.extra.credit_claim_threshold
            ),
            showroom_stage_lock=_as_int(
                extra.get("showroom_stage_lock"), cfg.extra.showroom_stage_lock
            ),
            mp3_fallback_mode=normalize_mode(
                extra.get("mp3_fallback_mode", cfg.extra.mp3_fallback_mode)
            ),
            kicked_pause_min=_as_int(extra.get("kicked_pause_min"), cfg.extra.kicked_pause_min),
        )

        mp1 = data.get("mp1", {}) or {}
        cfg.mp1 = Mp1Config(
            car_features=(
                parse_feature_list(mp1["car_features"])
                if "car_features" in mp1
                else list(cfg.mp1.car_features)
            )
        )

        mp2 = data.get("mp2", {}) or {}
        cfg.mp2 = Mp2Config(
            slipstream_mode=_as_bool(mp2.get("slipstream_mode"), cfg.mp2.slipstream_mode),
            car_features=(
                parse_feature_list(mp2["car_features"])
                if "car_features" in mp2
                else list(cfg.mp2.car_features)
            ),
        )

        mp3 = data.get("mp3", {}) or {}
        cfg.mp3 = Mp3Config(
            garage_positions=(
                parse_garage_positions(mp3["garage_positions"])
                if "garage_positions" in mp3
                else list(cfg.mp3.garage_positions)
            ),
            free_refuel=_as_bool(mp3.get("free_refuel"), cfg.mp3.free_refuel),
        )

        ch = data.get("carhunt", {}) or {}
        cfg.carhunt = CarHuntConfig(
            use_blue_tokens=_as_bool(ch.get("use_blue_tokens"), cfg.carhunt.use_blue_tokens),
            free_refuel=_as_bool(ch.get("free_refuel"), cfg.carhunt.free_refuel),
            free_ticket_refill=_as_bool(
                ch.get("free_ticket_refill"), cfg.carhunt.free_ticket_refill
            ),
            page_feature=str(ch.get("page_feature", cfg.carhunt.page_feature)),
            car_features=(
                parse_feature_list(ch["car_features"])
                if "car_features" in ch
                else list(cfg.carhunt.car_features)
            ),
            track_name=str(ch.get("track_name", cfg.carhunt.track_name)),
        )

        sh = data.get("special_hunt", {}) or {}
        cfg.special_hunt = SpecialHuntConfig(
            stage=_as_int(sh.get("stage"), cfg.special_hunt.stage),
            use_blue_tokens=_as_bool(sh.get("use_blue_tokens"), cfg.special_hunt.use_blue_tokens),
            free_ticket_refill=_as_bool(
                sh.get("free_ticket_refill"), cfg.special_hunt.free_ticket_refill
            ),
            page_feature=str(sh.get("page_feature", cfg.special_hunt.page_feature)),
            track_name=str(sh.get("track_name", cfg.special_hunt.track_name)),
        )

        sl = data.get("spotlight", {}) or {}
        cfg.spotlight = SpotlightConfig(
            stage=_as_int(sl.get("stage"), cfg.spotlight.stage),
            free_ticket_refill=_as_bool(
                sl.get("free_ticket_refill"), cfg.spotlight.free_ticket_refill
            ),
            garage_positions=(
                parse_garage_positions(sl["garage_positions"])
                if "garage_positions" in sl
                else list(cfg.spotlight.garage_positions)
            ),
            page_feature=str(sl.get("page_feature", cfg.spotlight.page_feature)),
        )

        sr = data.get("showroom", {}) or {}
        cfg.showroom = ShowroomConfig(
            stage=_as_int(sr.get("stage"), cfg.showroom.stage),
            free_refuel=_as_bool(sr.get("free_refuel"), cfg.showroom.free_refuel),
            free_ticket_refill=_as_bool(
                sr.get("free_ticket_refill"), cfg.showroom.free_ticket_refill
            ),
            garage_positions=(
                parse_garage_positions(sr["garage_positions"])
                if "garage_positions" in sr
                else list(cfg.showroom.garage_positions)
            ),
        )

        career = data.get("career", {}) or {}
        cfg.career = CareerConfig(
            chapter_position=_as_int(career.get("chapter_position"), cfg.career.chapter_position),
            car_features=(
                parse_feature_list(career["car_features"])
                if "car_features" in career
                else list(cfg.career.car_features)
            ),
        )

        custom = data.get("custom", {}) or {}
        cfg.custom = CustomTaskConfig(
            position=_as_int(custom.get("position"), cfg.custom.position),
            event_type=normalize_event_type(custom.get("event_type", cfg.custom.event_type)),
            page_feature=str(custom.get("page_feature", cfg.custom.page_feature)),
            car_features=(
                parse_feature_list(custom["car_features"])
                if "car_features" in custom
                else list(cfg.custom.car_features)
            ),
            track_name=str(custom.get("track_name", cfg.custom.track_name)),
        )

        return cfg


def resolve_project_root() -> Path:
    """Resolve the repository or PyInstaller ``--onedir`` application root."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    # src/a9auto/config.py -> repo root is 3 levels up
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "data").exists():
        return candidate
    return Path.cwd()


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def _load_yaml_dict(path: Path) -> dict[str, Any]:
    import yaml

    text = path.read_text(encoding="utf-8")
    loaded = yaml.safe_load(text)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected YAML mapping in {path}, got {type(loaded).__name__}")
    return loaded


def migrate_legacy_toml_dict(raw: dict[str, Any]) -> dict[str, Any]:
    """Translate a parsed legacy ``config.toml`` mapping into the YAML config schema.

    Safety guarantee: ``safety.spend_guard_enabled`` stays True and
    ``safety.allow_premium_spend`` stays False unless explicitly configured in YAML.
    """
    out: dict[str, Any] = {}

    task = raw.get("task", {}) or {}
    if task:
        out["task"] = {
            "mode": normalize_mode(task.get("模式", "mp2")),
            "car_hunt_interval_min": _as_int(task.get("寻车"), 61),
            "special_hunt_interval_min": _as_int(task.get("特殊寻车"), 0),
            "showroom_interval_min": _as_int(task.get("SHOWROOM"), 61),
            "spotlight_interval_min": _as_int(task.get("聚光灯"), 0),
            "bounty_racing_interval_min": _as_int(task.get("赏金竞速"), 0),
            "free_pack_interval_min": _as_int(task.get("免费抽卡"), 182),
            "gp_pack_interval_min": _as_int(task.get("大奖赛抽卡"), 242),
            "sponsor_pack_interval_min": _as_int(task.get("赞助商包"), 182),
            "vip_pack_interval_min": _as_int(task.get("VIP包"), 182),
            "daily_claim_interval_min": _as_int(task.get("每日领取"), 182),
            "restart_interval_min": _as_int(task.get("重启"), 0),
            "clash_enabled": _as_bool(task.get("擂台"), False),
        }

    extra = raw.get("extra", {}) or {}
    if extra:
        out["extra"] = {
            "enabled": _as_bool(extra.get("是否启用"), False),
            "task_schedule": list(extra.get("任务调度", ["重启", "SHOWROOM-2", "多人二-2"])),
            "time_limit_min": _as_int(extra.get("任务时间上限"), 0),
            "credit_claim_threshold": _as_int(extra.get("金币领取门槛"), 0),
            "showroom_stage_lock": _as_int(extra.get("SHOWROOM阶段"), 0),
            "mp3_fallback_mode": normalize_mode(extra.get("多三备选任务", "mp2")),
            "kicked_pause_min": _as_int(extra.get("顶号暂停"), 0),
        }
        black_timeout = _as_int(extra.get("黑屏超时"), 0)
        out["window"] = {
            "black_screen_timeout_s": black_timeout if black_timeout > 0 else 30,
            "restart_wait_s": _as_int(extra.get("重启等待时间"), 10),
            "custom_launch_path": str(extra.get("自定义启动路径", "")),
        }

    mp1 = raw.get("mp1", {}) or {}
    if mp1:
        out["mp1"] = {"car_features": parse_feature_list(mp1.get("feature", ""))}

    mp2 = raw.get("mp2", {}) or {}
    if mp2:
        out["mp2"] = {
            "slipstream_mode": _as_bool(mp2.get("滑流模式"), True),
            "car_features": parse_feature_list(mp2.get("车辆特征", "")),
        }

    mp3 = raw.get("mp3", {}) or {}
    if mp3:
        out["mp3"] = {
            "garage_positions": mp3.get("车库位置", []),
            "free_refuel": _as_bool(mp3.get("免费补油"), False),
        }

    carhunt = raw.get("carhunt", {}) or {}
    if carhunt:
        out["carhunt"] = {
            "use_blue_tokens": _as_bool(carhunt.get("蓝币寻车"), False),
            "free_refuel": _as_bool(carhunt.get("免费补油"), False),
            "free_ticket_refill": _as_bool(carhunt.get("免费补票"), True),
            "page_feature": str(carhunt.get("feature", "")),
            "car_features": parse_feature_list(carhunt.get("车辆特征", "")),
            "track_name": str(carhunt.get("赛道名称", "")),
        }

    sh = raw.get("special_hunt", {}) or {}
    if sh:
        out["special_hunt"] = {
            "stage": _as_int(sh.get("STAGE"), 6),
            "use_blue_tokens": _as_bool(sh.get("蓝币寻车"), False),
            "free_ticket_refill": _as_bool(sh.get("免费补票"), True),
            "page_feature": str(sh.get("feature", "")),
            "track_name": str(sh.get("赛道名称", "")),
        }

    sl = raw.get("spotlight", {}) or {}
    if sl:
        out["spotlight"] = {
            "stage": _as_int(sl.get("STAGE"), 1),
            "free_ticket_refill": _as_bool(sl.get("免费补票"), True),
            "garage_positions": sl.get("车库位置", []),
            "page_feature": str(sl.get("feature", "")),
        }

    sr = raw.get("showroom", {}) or {}
    if sr:
        out["showroom"] = {
            "stage": _as_int(sr.get("STAGE"), 1),
            "free_refuel": _as_bool(sr.get("免费补油"), True),
            "free_ticket_refill": _as_bool(sr.get("免费补票"), True),
            "garage_positions": sr.get("车库位置", []),
        }

    career = raw.get("career", {}) or {}
    if career:
        out["career"] = {
            "chapter_position": _as_int(career.get("位置"), 6),
            "car_features": parse_feature_list(career.get("车辆特征", "")),
        }

    custom = raw.get("custom", {}) or {}
    if custom:
        out["custom"] = {
            "position": _as_int(custom.get("位置"), 1),
            "event_type": normalize_event_type(custom.get("活动", "daily")),
            "page_feature": str(custom.get("feature", "")),
            "car_features": parse_feature_list(custom.get("车辆特征", "")),
            "track_name": str(custom.get("赛道名称", "")),
        }

    # Always preserve safety defaults on migration
    out["safety"] = {
        "spend_guard_enabled": True,
        "allow_premium_spend": False,
        "max_premium_spends_per_session": 0,
    }
    return out


def migrate_legacy_toml(
    toml_path: str | Path,
    output_yaml: str | Path | None = None,
    default_path: str | Path | None = None,
) -> AppConfig:
    """Load a legacy ``config.toml`` file, migrate it to ``AppConfig``, and optionally save YAML."""
    src = Path(toml_path)
    raw = parse_legacy_toml(src.read_text(encoding="utf-8-sig"))
    migrated = migrate_legacy_toml_dict(raw)

    base: dict[str, Any] = {}
    def_path = Path(default_path) if default_path else resolve_project_root() / "data" / "config.default.yaml"
    if def_path.exists():
        try:
            base = _load_yaml_dict(def_path)
        except ModuleNotFoundError:
            base = AppConfig().to_dict()

    cfg = AppConfig.from_dict(_deep_merge(base, migrated))
    if output_yaml is not None:
        save_config(cfg, output_yaml)
    return cfg


def save_config(cfg: AppConfig, path: str | Path) -> Path:
    """Persist an ``AppConfig`` instance to a YAML file."""
    import yaml

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    dumped = yaml.safe_dump(
        cfg.to_dict(),
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    target.write_text(dumped, encoding="utf-8")
    return target


def load_config(
    path: str | Path | None = None,
    default_path: str | Path | None = None,
) -> AppConfig:
    """Load typed ``AppConfig`` from YAML or legacy TOML, merged over defaults.

    Resolution order when ``path`` is omitted:
    1. ``<root>/config.yaml`` if present
    2. ``<root>/config.toml`` if present (automatically migrated in memory)
    3. ``<root>/data/config.default.yaml`` if present
    4. Built-in dataclass defaults
    """
    root = resolve_project_root()
    def_path = Path(default_path) if default_path else root / "data" / "config.default.yaml"

    base_dict: dict[str, Any] = {}
    if def_path.exists():
        try:
            base_dict = _load_yaml_dict(def_path)
        except ModuleNotFoundError:
            base_dict = AppConfig().to_dict()

    user_path: Path | None = Path(path) if path else None
    if user_path is None:
        yaml_root = root / "config.yaml"
        yaml_data = root / "data" / "config.yaml"
        toml_candidate = root / "config.toml"
        if yaml_root.exists():
            user_path = yaml_root
        elif yaml_data.exists():
            user_path = yaml_data
        elif toml_candidate.exists():
            user_path = toml_candidate

    override_dict: dict[str, Any] = {}
    if user_path is not None:
        if not user_path.exists():
            raise FileNotFoundError(f"Config file not found: {user_path}")
        if user_path.suffix.lower() == ".toml":
            raw_toml = parse_legacy_toml(user_path.read_text(encoding="utf-8-sig"))
            override_dict = migrate_legacy_toml_dict(raw_toml)
        else:
            override_dict = _load_yaml_dict(user_path)

    merged = _deep_merge(base_dict, override_dict)
    return AppConfig.from_dict(merged)
