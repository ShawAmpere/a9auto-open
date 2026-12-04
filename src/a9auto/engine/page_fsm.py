"""Page registry, finite-state recognizer, page stack, and incident recorder.

Provides 1-to-1 Windows PC parity with A9Auto 8.3.21 across all 71 registered pages:
- Full `calc_weight` overrides for all 18+ specialized pages.
- Full `verify` overrides for all 15 hot/verified pages (zero fail-closed stubs).
- Dynamic feature resolvers (`get_carhunt_feature`, `get_special_feature`,
  `get_spotlight_feature`, `get_showroom_feature`, `get_custom_event_feature`).
- `parse_mode` and `parse_racing` metadata extraction exposed via `match.parsed`.
- `match.action`, `match.args`, `match.next_page`, `match.parsed` on returned `PageMatch`.
"""

from __future__ import annotations

import datetime
import json
import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from a9auto.domain.models import IncidentSnapshot, PageMatch, PageSpec

logger = logging.getLogger(__name__)

# Mode string normalization for task/config gating
_MODE_TO_ZH: dict[str, str] = {
    "mp1": "多人一",
    "多人一": "多人一",
    "mp2": "多人二",
    "多人二": "多人二",
    "mp3": "多人三",
    "多人三": "多人三",
    "carhunt": "寻车",
    "car_hunt": "寻车",
    "寻车": "寻车",
    "special_hunt": "特殊寻车",
    "特殊寻车": "特殊寻车",
    "spotlight": "聚光灯",
    "聚光灯": "聚光灯",
    "showroom": "SHOWROOM",
    "SHOWROOM": "SHOWROOM",
    "career": "生涯",
    "生涯": "生涯",
    "custom": "自定义",
    "custom_event": "自定义",
    "自定义": "自定义",
    "gauntlet": "擂台",
    "擂台": "擂台",
    "bounty": "赏金竞速",
    "bounty_racing": "赏金竞速",
    "赏金竞速": "赏金竞速",
}


def _norm_mode_zh(value: Any) -> str:
    if not value:
        return ""
    raw = str(value).strip()
    return _MODE_TO_ZH.get(raw.lower(), _MODE_TO_ZH.get(raw, raw))


def _extract_cfg_feature(
    config: Any,
    section_en: str,
    section_zh: str,
    key_en: str = "page_feature",
    key_zh: str = "feature",
) -> str:
    if config is None:
        return ""
    if isinstance(config, Mapping):
        sec = config.get(section_en)
        if not isinstance(sec, Mapping):
            sec = config.get(section_zh)
        if isinstance(sec, Mapping):
            val = sec.get(key_en)
            if val is None or val == "":
                val = sec.get(key_zh)
            return str(val or "").strip()
        return ""
    sec_obj = getattr(config, section_en, None)
    if sec_obj is not None:
        val = getattr(sec_obj, key_en, None)
        if val is None or val == "":
            val = getattr(sec_obj, key_zh, None)
        return str(val or "").strip()
    return ""


def _extract_cfg_mode(config: Any) -> str:
    if config is None:
        return ""
    if isinstance(config, Mapping):
        if "模式" in config and isinstance(config["模式"], str):
            return _norm_mode_zh(config["模式"])
        task = config.get("task")
        if isinstance(task, Mapping):
            return _norm_mode_zh(task.get("mode") or task.get("模式"))
        return ""
    task_obj = getattr(config, "task", None)
    if task_obj is not None:
        return _norm_mode_zh(getattr(task_obj, "mode", ""))
    return ""


# ---------------------------------------------------------------------------
# Dynamic feature resolvers (1-to-1 with core_actions_common_get_*_feature)
# ---------------------------------------------------------------------------


def get_carhunt_feature(config: Any = None) -> str:
    """Return configured Car Hunt page feature string (or `''`)."""
    return _extract_cfg_feature(config, "carhunt", "寻车")


def get_special_feature(config: Any = None) -> str:
    """Return configured Special Hunt page feature string (or `'Not Set'`)."""
    val = _extract_cfg_feature(config, "special_hunt", "特殊寻车")
    return val if val else "Not Set"


get_special_hunt_feature = get_special_feature


def get_spotlight_feature(config: Any = None) -> str:
    """Return configured Spotlight Event page feature string (or `'Not Set'`)."""
    val = _extract_cfg_feature(config, "spotlight", "聚光灯")
    return val if val else "Not Set"


def get_showroom_feature(config: Any = None) -> str:
    """Return configured Showroom feature string (or `'SHOWROOM'`)."""
    val = _extract_cfg_feature(config, "showroom", "SHOWROOM")
    return val if val else "SHOWROOM"


def get_custom_event_feature(config: Any = None) -> str:
    """Return configured Custom Event page feature string (or `''`)."""
    return _extract_cfg_feature(config, "custom", "自定义")


get_feature = get_custom_event_feature


# ---------------------------------------------------------------------------
# Verification & parsing specs
# ---------------------------------------------------------------------------

_SIMPLE_VERIFY_RULES: dict[str, str] = {
    "world_series": "is_mp1",
    "season_series": "is_mp2",
    "carhunt": "is_carhunt_page",
    "car_info": "is_car_info",
    "select_car": "is_select_car",
    "coop_series": "is_mp3",
}

# (crop_1080p, accepted_tokens, required_task_zh_or_None)
_CROP_VERIFY_SPECS: dict[str, tuple[tuple[int, int, int, int], tuple[str, ...], str | None]] = {
    "career_start_6": ((266, 932, 477, 990), ("/18",), "生涯"),
    "spotlight_event": ((169, 608, 384, 656), ("需要",), "聚光灯"),
    "spotlight_event_start": ((109, 916, 248, 945), ("最佳",), "聚光灯"),
    "special_hunt": ((350, 890, 540, 940), ("完成",), "特殊寻车"),
    "special_hunt_start": ((350, 950, 508, 1019), ("完成",), "特殊寻车"),
    "showroom": ((320, 920, 600, 974), ("完成",), "SHOWROOM"),
    "showroom_start": ((100, 920, 400, 974), ("完成",), "SHOWROOM"),
    "race_reward": ((1550, 920, 1760, 980), ("继续", "错失机会", "NEXT"), None),
    "milestone_reward": ((791, 44, 1108, 116), ("恭喜", "GRATULATIONS"), None),
}

_CONTINUE_VERIFY_CROPS: tuple[tuple[int, int, int, int], ...] = (
    (1524, 907, 1821, 984),
    (1386, 888, 1715, 960),
)
_CONTINUE_VERIFY_TOKENS: tuple[str, ...] = ("继续", "领取", "加油")

_SELECT_CAR_ENTRY_PAGES: frozenset[str] = frozenset(
    {
        "world_series",
        "trial_series",
        "season_series",
        "coop_series",
        "career_start_2",
        "career_start_4",
        "career_start_6",
        "carhunt",
        "special_hunt_start",
        "spotlight_event_start",
        "showroom_start",
        "custom_event",
        "start_race",
    }
)

_SELECT_CAR_EXCLUDED_PREV_PAGES: frozenset[str] = frozenset(
    {
        "race_results",
        "race_reward",
        "race_score",
        "milestone_reward",
        "racing",
        "empty",
        "next_button_page",
    }
)

_PAGE_PARSE_MODE_MAP: dict[str, str] = {
    "world_series": "多人一",
    "season_series": "多人二",
    "coop_series": "多人三",
    "carhunt": "寻车",
    "spotlight_event": "聚光灯",
    "spotlight_event_start": "聚光灯",
    "special_hunt": "特殊寻车",
    "special_hunt_start": "特殊寻车",
    "showroom": "SHOWROOM",
    "showroom_start": "SHOWROOM",
    "career_start_2": "生涯",
    "career_start_6": "生涯",
    "custom_event": "自定义",
    "drive_syndicate": "赏金竞速",
    "gauntlet_home": "擂台",
    "gauntlet_select_opponent": "擂台",
}

_HOME_ZH_RE = re.compile(r"主页|集结通行证|每日赛事|特殊赛事|多人游戏")
_HOME_EN_RE = re.compile(r"HOME|UNITE PASS|DAILY EVENTS|SPECIAL EVENTS|MULTIPLAYER")


def in_home_text(text: str) -> bool:
    """Return True if OCR text contains at least two distinct home-bar markers."""
    if not text:
        return False
    zh = set(_HOME_ZH_RE.findall(text))
    en = set(_HOME_EN_RE.findall(text))
    return max(len(zh), len(en)) >= 2


@dataclass
class ResolvedPageMatch(PageMatch):
    """PageMatch enriched with routing fields (`action`, `args`, `next_page`) and `parsed` metadata."""

    action: str = ""
    args: tuple[Any, ...] = ()
    next_page: tuple[str, ...] = ()
    parsed: dict[str, Any] = field(default_factory=dict)


class PageStack:
    """Fixed-capacity history of recently observed pages (default capacity: 10)."""

    def __init__(self, maxlen: int = 10) -> None:
        self._maxlen = max(1, int(maxlen))
        self._items: deque[str] = deque(maxlen=self._maxlen)

    @property
    def maxlen(self) -> int:
        return self._maxlen

    def push(self, page_name: str) -> None:
        if page_name:
            self._items.append(page_name)

    def last(self) -> str | None:
        return self._items[-1] if self._items else None

    def items(self) -> tuple[str, ...]:
        return tuple(self._items)

    def is_full(self) -> bool:
        return len(self._items) == self._maxlen

    def is_uniform(self, allowed: set[str] | frozenset[str] | tuple[str, ...] | None = None) -> bool:
        if not self.is_full():
            return False
        unique = set(self._items)
        if len(unique) != 1:
            return False
        if allowed is not None:
            return next(iter(unique)) in allowed
        return True

    def trailing_streak(self, page_name: str) -> int:
        count = 0
        for item in reversed(self._items):
            if item == page_name:
                count += 1
            else:
                break
        return count

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)


class IncidentRecorder:
    """Persists incident metadata + optional screenshot in `logs/incidents/` with rotation."""

    def __init__(
        self,
        directory: str | Path = "logs/incidents",
        *,
        max_incidents: int = 20,
    ) -> None:
        self.directory = Path(directory)
        self.max_incidents = max(1, int(max_incidents))
        self._lock = threading.RLock()
        self._seq = 0

    def record(
        self,
        snapshot_info: IncidentSnapshot,
        *,
        frame_snapshot: Any = None,
    ) -> IncidentSnapshot:
        """Write incident JSON (and PNG if frame_snapshot provided) and rotate old files."""
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._seq += 1
            ts_ms = int(snapshot_info.timestamp * 1000)
            stem = f"incident_{ts_ms}_{self._seq:04d}"
            json_path = self.directory / f"{stem}.json"
            img_path: Path | None = None

            if frame_snapshot is not None:
                img_path = self._save_frame(frame_snapshot, self.directory / f"{stem}.png")

            snapshot_info.json_path = str(json_path)
            snapshot_info.screenshot_path = str(img_path) if img_path is not None else None

            with json_path.open("w", encoding="utf-8") as fh:
                json.dump(snapshot_info.to_dict(), fh, ensure_ascii=False, indent=2)
                fh.write("\n")

            self._prune()
            return snapshot_info

    @staticmethod
    def _save_frame(frame_snapshot: Any, target: Path) -> Path | None:
        try:
            encode_png = getattr(frame_snapshot, "encode_png", None)
            if callable(encode_png):
                data = encode_png()
                if isinstance(data, (bytes, bytearray)):
                    target.write_bytes(bytes(data))
                    return target
            encode_jpeg = getattr(frame_snapshot, "encode_jpeg", None)
            if callable(encode_jpeg):
                jpg_target = target.with_suffix(".jpg")
                data = encode_jpeg()
                if isinstance(data, (bytes, bytearray)):
                    jpg_target.write_bytes(bytes(data))
                    return jpg_target
            save_fn = getattr(frame_snapshot, "save", None)
            if callable(save_fn):
                save_fn(str(target))
                return target
            to_pil = getattr(frame_snapshot, "to_pil", None)
            if callable(to_pil):
                img = to_pil()
                img.save(str(target))
                return target
        except Exception as exc:
            logger.warning("Failed to save incident screenshot %s: %s", target, exc)
        return None

    def _prune(self) -> None:
        json_files = sorted(self.directory.glob("incident_*.json"))
        overflow = len(json_files) - self.max_incidents
        if overflow <= 0:
            return
        for old_json in json_files[:overflow]:
            stem = old_json.stem
            for ext in (".json", ".png", ".jpg"):
                candidate = self.directory / f"{stem}{ext}"
                try:
                    if candidate.exists():
                        candidate.unlink()
                except OSError:
                    pass

    def list_incidents(self) -> list[Path]:
        if not self.directory.exists():
            return []
        return sorted(self.directory.glob("incident_*.json"))


class PageRegistry:
    """Loads declarative PageSpec rules from `data/rules/pages.yaml`."""

    def __init__(
        self,
        pages: list[PageSpec] | None = None,
        *,
        unregistered_page_ids: tuple[str, ...] = (),
        task_dispatch_pages: frozenset[str] = frozenset(),
        force_task_dispatch_pages: frozenset[str] = frozenset(),
        showroom_feature_car_mapping: Mapping[str, str] | None = None,
    ) -> None:
        specs = list(pages) if pages is not None else []
        if not any(spec.name == "empty" for spec in specs):
            specs.insert(0, PageSpec(name="empty", class_name="Empty", doc="Empty"))
        self._ordered: list[PageSpec] = specs
        self._by_name: dict[str, PageSpec] = {spec.name: spec for spec in specs}
        self.unregistered_page_ids = tuple(unregistered_page_ids)
        self.task_dispatch_pages = frozenset(task_dispatch_pages)
        self.force_task_dispatch_pages = frozenset(force_task_dispatch_pages)
        self.showroom_feature_car_mapping: dict[str, str] = dict(showroom_feature_car_mapping or {})

    @classmethod
    def default_yaml_path(cls) -> Path:
        cwd_candidate = Path.cwd() / "data" / "rules" / "pages.yaml"
        if cwd_candidate.exists():
            return cwd_candidate
        return Path(__file__).resolve().parents[3] / "data" / "rules" / "pages.yaml"

    @classmethod
    def from_yaml(cls, path: str | Path | None = None) -> PageRegistry:
        target = Path(path) if path is not None else cls.default_yaml_path()
        if not target.exists():
            logger.warning("pages.yaml not found at %s; using minimal empty registry", target)
            return cls()

        with target.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}

        raw_pages = data.get("pages", [])
        if isinstance(raw_pages, Mapping):
            rows = [
                {"name": name, **(entry if isinstance(entry, Mapping) else {})}
                for name, entry in raw_pages.items()
            ]
        elif isinstance(raw_pages, list):
            rows = [r for r in raw_pages if isinstance(r, Mapping)]
        else:
            rows = []

        specs: list[PageSpec] = []
        for row in rows:
            name = str(row.get("name", "")).strip()
            if not name:
                continue
            next_raw = row.get("next_page", ())
            if isinstance(next_raw, str):
                next_page: tuple[str, ...] = (next_raw,) if next_raw else ()
            elif isinstance(next_raw, (list, tuple)):
                next_page = tuple(str(x) for x in next_raw if x)
            else:
                next_page = ()

            args_raw = row.get("args", ())
            args = tuple(args_raw) if isinstance(args_raw, (list, tuple)) else (args_raw,) if args_raw else ()

            overrides_raw = row.get("native_overrides", ())
            overrides = (
                tuple(str(x) for x in overrides_raw if x)
                if isinstance(overrides_raw, (list, tuple))
                else ()
            )

            specs.append(
                PageSpec(
                    name=name,
                    class_name=str(row.get("class_name", "")),
                    doc=str(row.get("doc", row.get("__doc__", ""))),
                    feature=str(row.get("feature", "") or ""),
                    feature_zh=str(row.get("feature_zh", "") or ""),
                    part_match=bool(row.get("part_match", False)),
                    hot_page=bool(row.get("hot_page", False)),
                    next_page=next_page,
                    host_page=bool(row.get("host_page", False)),
                    page_instance=bool(row.get("page_instance", False)),
                    action=str(row.get("action", "") or ""),
                    args=args,
                    dynamic_feature=str(row.get("dynamic_feature", "") or ""),
                    native_overrides=overrides,
                )
            )

        return cls(
            specs,
            unregistered_page_ids=tuple(str(x) for x in data.get("unregistered_page_ids", []) or []),
            task_dispatch_pages=frozenset(str(x) for x in data.get("task_dispatch_pages", []) or []),
            force_task_dispatch_pages=frozenset(
                str(x) for x in data.get("force_task_dispatch_pages", []) or []
            ),
            showroom_feature_car_mapping=data.get("showroom_feature_car_mapping") or {},
        )

    def get(self, name: str) -> PageSpec | None:
        return self._by_name.get(name)

    def all_specs(self) -> list[PageSpec]:
        return list(self._ordered)

    def __len__(self) -> int:
        return len(self._ordered)


def _ocr_read_crop(
    ocr: Any,
    snapshot: Any,
    crop: tuple[int, int, int, int],
    *,
    edge_check: bool = True,
) -> str:
    """Read a single-line crop from either OcrEngine.read_region or mock _get_text."""
    if ocr is None:
        return ""
    read_region = getattr(ocr, "read_region", None)
    if callable(read_region):
        try:
            return str(
                read_region(
                    snapshot,
                    crop=crop,
                    single_line=True,
                    edge_check=edge_check,
                    replace_newlines=True,
                )
                or ""
            )
        except TypeError:
            return str(
                read_region(
                    snapshot,
                    crop=crop,
                    single_line=True,
                    replace_newlines=True,
                )
                or ""
            )
    get_text = getattr(ocr, "get_text", None) or getattr(ocr, "_get_text", None)
    if callable(get_text):
        try:
            return str(
                get_text(
                    crop=crop,
                    replace=True,
                    line_type="SINGLE_LINE",
                    edge_check=edge_check,
                    snapshot=snapshot,
                )
                or ""
            )
        except TypeError:
            try:
                return str(get_text(crop=crop, replace=True, line_type="SINGLE_LINE") or "")
            except TypeError:
                return ""
    return ""


def _ocr_read_full(ocr: Any, snapshot: Any) -> str:
    """Read full-frame OCR text from OcrEngine or test mock."""
    if ocr is None:
        return ""
    get_full_text = getattr(ocr, "get_full_text", None)
    if callable(get_full_text):
        return str(get_full_text(snapshot) or "")
    read_region = getattr(ocr, "read_region", None)
    if callable(read_region):
        return str(read_region(snapshot, crop=None, single_line=False) or "")
    get_text = getattr(ocr, "get_text", None) or getattr(ocr, "_get_text", None)
    if callable(get_text):
        try:
            return str(get_text(snapshot=snapshot) or "")
        except TypeError:
            return str(get_text() or "")
    return ""


def _ocr_check_rule(
    ocr: Any,
    rule_name: str,
    snapshot: Any,
    *,
    config: Any = None,
) -> bool:
    """Invoke an OCR boolean predicate rule cleanly (preferring custom methods when present)."""
    if ocr is None:
        return False
    # Custom feature-aware predicate takes precedence over raw YAML token match
    if rule_name == "is_carhunt_page":
        method = getattr(ocr, "is_carhunt_page", None)
        if callable(method):
            try:
                return bool(method(snapshot, config=config))
            except TypeError:
                try:
                    return bool(method(snapshot))
                except TypeError:
                    return bool(method())

    evaluate_rule = getattr(ocr, "evaluate_rule", None) or getattr(ocr, "check_rule", None)
    if callable(evaluate_rule):
        try:
            return bool(evaluate_rule(rule_name, snapshot))
        except KeyError:
            pass
    method = getattr(ocr, rule_name, None)
    if callable(method):
        try:
            return bool(method(snapshot))
        except TypeError:
            return bool(method())
    return False


class PageFSM:
    """Evaluates all 71 page weights, hot-page verification, and metadata parsing."""

    def __init__(
        self,
        registry: PageRegistry | None = None,
        *,
        ocr: Any = None,
        config: Any = None,
        current_task: str | None = None,
        stack_capacity: int = 10,
        incident_recorder: IncidentRecorder | None = None,
        dynamic_features: Mapping[str, Callable[..., str]] | None = None,
        on_page: Callable[[PageMatch], Any] | None = None,
        clock: Callable[[], float] = time.time,
        empty_incident_threshold: int = 10,
    ) -> None:
        self.registry = registry if registry is not None else PageRegistry.from_yaml()
        self.ocr = ocr
        self.config = config
        self.current_task: str | None = _norm_mode_zh(current_task) if current_task else None
        self.stack = PageStack(maxlen=stack_capacity)
        self.incident_recorder = incident_recorder
        self.dynamic_features: dict[str, Callable[..., str]] = dict(dynamic_features or {})
        self.on_page = on_page
        self.clock = clock
        self.empty_incident_threshold = max(1, int(empty_incident_threshold))
        self.last_match: PageMatch | None = None
        self._empty_streak = 0

    def _call_dynamic_feature(self, name: str, config: Any) -> str:
        custom = self.dynamic_features.get(name)
        if callable(custom):
            try:
                return str(custom(config) or "")
            except TypeError:
                return str(custom() or "")

        builtins: dict[str, Callable[[Any], str]] = {
            "get_carhunt_feature": get_carhunt_feature,
            "get_special_feature": get_special_feature,
            "get_special_hunt_feature": get_special_feature,
            "get_spotlight_feature": get_spotlight_feature,
            "get_showroom_feature": get_showroom_feature,
            "get_feature": get_custom_event_feature,
            "get_custom_event_feature": get_custom_event_feature,
        }
        fn = builtins.get(name)
        if fn is not None:
            return str(fn(config) or "")
        return ""

    def _resolve_feature(self, spec: PageSpec, config: Any = None) -> str:
        eff_cfg = config if config is not None else self.config
        if spec.dynamic_feature:
            return self._call_dynamic_feature(spec.dynamic_feature, eff_cfg)
        return spec.feature

    def _pattern_counts(self, spec: PageSpec, text: str, *, config: Any = None) -> tuple[int, int]:
        en_pat = self._resolve_feature(spec, config=config)
        zh_pat = spec.feature_zh
        en_count = len(re.findall(en_pat, text)) if en_pat and en_pat != "Not Set" else 0
        zh_count = len(re.findall(zh_pat, text)) if zh_pat else 0
        return en_count, zh_count

    def _last_mode(self) -> str:
        if self.last_match is None:
            return ""
        parsed = getattr(self.last_match, "parsed", None)
        if isinstance(parsed, Mapping) and parsed.get("mode"):
            return _norm_mode_zh(parsed["mode"])
        return _PAGE_PARSE_MODE_MAP.get(self.last_match.name, "")

    def calc_weight(
        self,
        spec: PageSpec,
        text: str,
        *,
        config: Any = None,
        current_task: str | None = None,
    ) -> tuple[int, bool]:
        """Compute `(weight, has_next)` for `spec` against full-frame OCR text."""
        n = spec.name
        eff_cfg = config if config is not None else self.config
        eff_task = _norm_mode_zh(current_task) if current_task else (self.current_task or "")
        last_name = self.last_match.name if self.last_match is not None else None
        last_mode = self._last_mode()
        has = lambda *tokens: any(t in text for t in tokens)

        if n == "drive_syndicate":
            return (10 if has("下一奖励", "1000000") and has("任务") else 0), False

        if n == "racing":
            return (10 if "路程" in text and "排名" in text else 0), False

        if n == "start_race":
            return (10 if "比赛" in text and "剩余时间" in text else 0), False

        if n == "season_series":
            matched = (
                has("SEASON SERIES", "in teams")
                and has("MY POSITION", "REWARDS", "GET READY")
            ) or ("赛季系列赛" in text and "排行榜" in text)
            return (10 if matched else 0), False

        if n == "carhunt":
            ch_feat = get_carhunt_feature(eff_cfg)
            if ch_feat and ch_feat in text and "单人奖励" in text:
                return 10, False
            if re.findall(r"寻车.*单人奖励", text) or re.findall(r"HUNT.*单人奖励", text):
                return 10, False
            if spec.feature and re.findall(spec.feature, text):
                return 10, False
            return 0, False

        if n == "car_info":
            en_c, zh_c = self._pattern_counts(spec, text, config=eff_cfg)
            if en_c >= 2:
                return en_c, False
            if zh_c >= 2:
                return zh_c, False
            return 0, False

        if n == "spotlight_event":
            feat = self._resolve_feature(spec, config=eff_cfg)
            if feat and feat != "Not Set" and feat in text and "剩余时间" in text and "最佳得分" not in text:
                return 10, False
            return 0, False

        if n == "special_hunt":
            feat = self._resolve_feature(spec, config=eff_cfg)
            if has("CAR HUNT", "寻车"):
                return 0, False
            if feat and feat != "Not Set" and feat in text:
                if ("ENDS IN" in text and "Completing" in text and "GET MORE" in text) or (
                    "剩余时间" in text and "完成" in text and "更多" in text
                ):
                    return 10, False
            return 0, False

        if n == "special_hunt_start":
            feat = self._resolve_feature(spec, config=eff_cfg)
            if has("CAR HUNT", "寻车"):
                return 0, False
            if feat and feat != "Not Set" and feat in text:
                if ("ENDS IN" in text and "Completing" in text and "GET MORE" not in text) or (
                    "剩余时间" in text and "完成" in text and "更多" not in text
                ):
                    return 10, False
            return 0, False

        if n == "showroom":
            if has("CAR HUNT", "寻车"):
                return 0, False
            sr_ctx = (last_mode == "SHOWROOM") or (eff_task == "SHOWROOM")
            if sr_ctx and (
                ("ENDS IN" in text and "Completing" in text and "NEED" in text)
                or ("剩余时间" in text and "完成" in text and "需要" in text)
            ):
                return 10, False
            return 0, False

        if n == "showroom_start":
            sr_ctx = (last_mode == "SHOWROOM") or (eff_task == "SHOWROOM")
            if sr_ctx and (
                ("Completing" in text and "ENDS IN" not in text)
                or ("完成" in text and "剩余时间" not in text and "你已经完成" not in text)
            ):
                return 10, False
            return 0, False

        if n == "continue_page":
            # Low priority fallback when only generic "继续" appears without higher-specificity screens
            if has("FLAGS", "NEXT FREE", "NEXT MILESTONE", "NEXT PACK", "TOTAL CREDITS"):
                return 0, False
            if has("比赛奖励", "比赛结果", "RACE REWARDS", "RACE RESULTS", "恭喜", "GRATULATIONS", "获胜者", "WINNER", "车辆选择", "最大速度"):
                return 0, False
            return (1 if "继续" in text else 0), False

        if n == "select_car":
            if "挑战" in text and "车辆选择" in text and "比赛" in text:
                return 10, False
            if "车辆选择" in text:
                return 10, False
            en_c, _ = self._pattern_counts(spec, text, config=eff_cfg)
            if en_c > 0:
                return 10, False
            if last_name is not None and last_name not in _SELECT_CAR_ENTRY_PAGES and last_name not in ("select_car", "car_info", "tickets"):
                return 0, False
            tu = len(re.findall("图", text))
            frac = len(re.findall(r"\d/\d", text))
            maxed = len(re.findall("完全升级", text))
            if (tu >= 3 and frac >= 3) or (frac >= 5 and tu >= 2) or (maxed >= 2 and frac >= 2):
                return 10, False
            return 0, False

        if n == "career":
            return (10 if in_home_text(text) and has("快速比赛", "QUICK") else 0), False

        if n == "multi_player":
            return (10 if in_home_text(text) and has("分屏", "SCREEN") else 0), False

        if n == "legend_pass":
            return (10 if in_home_text(text) and has("WELCOME", "BENEFITS", "福利", "欢迎") else 0), False

        if n == "credits_shop":
            token = spec.feature or "CREDITS"
            return (10 if text.count(token) >= 4 else 0), False

        if n == "switch_home":
            times = re.findall(r"\d+:\d\d", text)
            if times and has("确定", "选项"):
                try:
                    parts = times[0].split(":")
                    if len(parts) == 2 and int(parts[1]) == datetime.datetime.now().minute:
                        return 10, False
                except ValueError:
                    pass
            en_c, _ = self._pattern_counts(spec, text, config=eff_cfg)
            return (10 if en_c > 0 else 0), False

        if n == "next_button_page":
            has_next = not has(
                "FLAGS", "NEXT FREE", "NEXT MILESTONE", "NEXT PACK", "TOTAL CREDITS"
            ) and ("NEXT" in text)
            return (10 if has_next else 0), has_next

        if n == "vip_reward":
            if has("ENDS IN", "剩余时间"):
                return 0, False
            a, b = self._pattern_counts(spec, text, config=eff_cfg)
            return (10 if (a or b) else 0), False

        if n == "milestone_reward":
            if ("ADDED" in text and "BANK" in text) or has("每日目标", "YOU REACHED", "你达成了"):
                return 0, False
            if has("GRATULATIONS", "恭喜", "BUTTON TO SKIP"):
                return 10, False
            return 0, False

        if n == "race_results":
            if has("WIN THE RACE"):
                return 0, False
            if has("RACE RESULTS"):
                return 10, False
            return max(self._pattern_counts(spec, text, config=eff_cfg)), False

        if n == "race_score":
            if has("WIN THE RACE"):
                return 0, False
            if has("WINNER") or ("获胜者" in text and "你的排名" in text):
                return 10, False
            return max(self._pattern_counts(spec, text, config=eff_cfg)), False

        if n == "race_reward":
            if has("WIN THE RACE", "ENDS IN", "俱乐部奖励"):
                return 0, False
            if has("RACE REWARDS", "THESE REWARDS", "比赛奖励", "比赛结果") or re.search(
                r"比赛.*奖励", text
            ):
                return 10, False
            return max(self._pattern_counts(spec, text, config=eff_cfg)), False

        a, b = self._pattern_counts(spec, text, config=eff_cfg)
        weight = max(a, b) if spec.part_match else (10 if (a or b) else 0)
        return weight, False

    def verify_page(
        self,
        spec: PageSpec,
        snapshot: Any = None,
        *,
        config: Any = None,
        current_task: str | None = None,
    ) -> bool:
        """Run fast crop/rule verification for any hot page or verified page."""
        n = spec.name
        eff_cfg = config if config is not None else self.config
        eff_task = _norm_mode_zh(current_task) if current_task else (self.current_task or "")

        if n == "coop_series":
            cfg_mode = _extract_cfg_mode(eff_cfg)
            if eff_task and eff_task != "多人三":
                return False
            if not eff_task and cfg_mode and cfg_mode != "多人三":
                return False
            return _ocr_check_rule(self.ocr, "is_mp3", snapshot, config=eff_cfg)

        if n == "select_car":
            last_name = self.last_match.name if self.last_match is not None else None
            if last_name in _SELECT_CAR_EXCLUDED_PREV_PAGES:
                return False
            return _ocr_check_rule(self.ocr, "is_select_car", snapshot, config=eff_cfg)

        if n in _SIMPLE_VERIFY_RULES:
            return _ocr_check_rule(self.ocr, _SIMPLE_VERIFY_RULES[n], snapshot, config=eff_cfg)

        if n in _CROP_VERIFY_SPECS:
            crop, tokens, req_task = _CROP_VERIFY_SPECS[n]
            if req_task and eff_task and eff_task != req_task:
                return False
            text = _ocr_read_crop(self.ocr, snapshot, crop, edge_check=True)
            upper = text.upper()
            return any((tok in text or tok in upper) for tok in tokens)

        if n == "continue_page":
            for crop in _CONTINUE_VERIFY_CROPS:
                text = _ocr_read_crop(self.ocr, snapshot, crop, edge_check=True)
                if any(tok in text for tok in _CONTINUE_VERIFY_TOKENS):
                    return True
            return False

        return True

    def parse_page(
        self,
        spec: PageSpec,
        text: str = "",
        *,
        snapshot: Any = None,
        current_task: str | None = None,
    ) -> dict[str, Any]:
        """Extract structured metadata (`mode`, `position`, `progress`, `touchdriver`) for a matched page."""
        parsed: dict[str, Any] = {}
        eff_task = _norm_mode_zh(current_task) if current_task else (self.current_task or "")

        if spec.name in _PAGE_PARSE_MODE_MAP:
            parsed["mode"] = _PAGE_PARSE_MODE_MAP[spec.name]
        elif eff_task:
            parsed["mode"] = eff_task

        if spec.name == "racing":
            pos_matches = re.findall(r"\d/\d", text) if text else []
            prog_matches = re.findall(r"(\d+)%", text) if text else []
            parsed["position"] = pos_matches[0] if pos_matches else None
            progress_val: int | None = None
            if prog_matches:
                candidate = int(prog_matches[0])
                if 0 <= candidate <= 100:
                    progress_val = candidate
            parsed["progress"] = progress_val
            td: int | None = None
            if snapshot is not None and self.ocr is not None:
                get_td = getattr(self.ocr, "get_touchdriver", None)
                if callable(get_td):
                    try:
                        td = int(get_td(snapshot))
                    except Exception:
                        td = None
            parsed["touchdriver"] = td

        return parsed

    def _build_match(
        self,
        spec: PageSpec,
        *,
        weight: int,
        verified: bool,
        text: str,
        timestamp: float,
        has_next: bool,
        previous_page: str | None,
        snapshot: Any = None,
        current_task: str | None = None,
    ) -> ResolvedPageMatch:
        parsed = self.parse_page(spec, text, snapshot=snapshot, current_task=current_task)
        return ResolvedPageMatch(
            name=spec.name,
            spec=spec,
            weight=weight,
            verified=verified,
            text=text,
            timestamp=timestamp,
            has_next=has_next,
            previous_page=previous_page,
            action=spec.action,
            args=spec.args,
            next_page=spec.next_page,
            parsed=parsed,
        )

    def verify_hot_page(
        self,
        snapshot: Any = None,
        *,
        config: Any = None,
        current_task: str | None = None,
    ) -> ResolvedPageMatch | None:
        """Fast-path verify if the last recognized `hot_page` is still active."""
        if self.last_match is None or not self.last_match.spec.hot_page:
            return None
        spec = self.last_match.spec
        if self.verify_page(spec, snapshot=snapshot, config=config, current_task=current_task):
            now = self.clock()
            match = self._build_match(
                spec,
                weight=10,
                verified=True,
                text="",
                timestamp=now,
                has_next=False,
                previous_page=self.last_match.name,
                snapshot=snapshot,
                current_task=current_task,
            )
            self._commit_match(match, snapshot=snapshot)
            return match
        return None

    def _detect_home_section_fast(
        self,
        snapshot: Any,
        *,
        current_task: str | None = None,
    ) -> ResolvedPageMatch | None:
        """Fast-path home-tab detection using `ocr.in_home` + `ocr.get_home_section`."""
        if snapshot is None or self.ocr is None:
            return None
        get_section = getattr(self.ocr, "get_home_section", None)
        if not callable(get_section):
            return None
        in_home_fn = getattr(self.ocr, "in_home", None)
        is_home = False
        if callable(in_home_fn):
            try:
                is_home = bool(in_home_fn(snapshot))
            except Exception:
                is_home = False
        if not is_home:
            return None
        try:
            section = get_section(snapshot)
        except Exception:
            section = None
        if not section:
            return None
        spec = self.registry.get(str(section))
        if spec is None:
            return None
        prev_name = self.last_match.name if self.last_match is not None else None
        match = self._build_match(
            spec,
            weight=10,
            verified=True,
            text="",
            timestamp=self.clock(),
            has_next=False,
            previous_page=prev_name,
            snapshot=snapshot,
            current_task=current_task,
        )
        self._commit_match(match, snapshot=snapshot)
        return match

    def identify(
        self,
        snapshot: Any = None,
        *,
        text: str | None = None,
        next_page: str | None = None,
        next_page_hint: str | None = None,
        config: Any = None,
        current_task: str | None = None,
        check_hot_page: bool = True,
    ) -> ResolvedPageMatch:
        """Recognize the current game page from a FrameSnapshot and/or OCR text."""
        eff_cfg = config if config is not None else self.config
        eff_task = _norm_mode_zh(current_task) if current_task else (self.current_task or "")
        prev_name = self.last_match.name if self.last_match is not None else None

        # 1. Hot-page fast verify (skips full-frame OCR)
        if check_hot_page and text is None and next_page is None and snapshot is not None:
            hot = self.verify_hot_page(snapshot=snapshot, config=eff_cfg, current_task=eff_task)
            if hot is not None:
                return hot

        # 2. Next-page hint fast verify when the hinted page has a fast verify override
        hint_name = next_page_hint
        if hint_name and text is None and snapshot is not None:
            hint_spec = self.registry.get(hint_name)
            if hint_spec is not None and "verify" in hint_spec.native_overrides:
                if self.verify_page(hint_spec, snapshot=snapshot, config=eff_cfg, current_task=eff_task):
                    match = self._build_match(
                        hint_spec,
                        weight=10,
                        verified=True,
                        text="",
                        timestamp=self.clock(),
                        has_next=False,
                        previous_page=prev_name,
                        snapshot=snapshot,
                        current_task=eff_task,
                    )
                    self._commit_match(match, snapshot=snapshot)
                    return match

        # 3. Fast home-bar section detection (handles special_events/daily_events/multi_player/career/legend_pass)
        if text is None and next_page is None and snapshot is not None:
            home_match = self._detect_home_section_fast(snapshot, current_task=eff_task)
            if home_match is not None:
                return home_match

        # 4. Full-frame OCR + calc_weight across all 71 registered pages
        ocr_text = text if text is not None else _ocr_read_full(self.ocr, snapshot)
        now = self.clock()

        candidates: list[tuple[int, PageSpec, bool]] = []
        for spec in self.registry.all_specs():
            if spec.name == "empty":
                continue
            if next_page and spec.name == next_page:
                candidates.append((10, spec, False))
                continue
            weight, has_next = self.calc_weight(
                spec,
                ocr_text,
                config=eff_cfg,
                current_task=eff_task,
            )
            if weight > 0:
                candidates.append((weight, spec, has_next))

        if candidates:
            # Stable tie-breaking follows YAML/native publication order
            best_weight, best_spec, best_has_next = max(
                candidates, key=lambda item: item[0]
            )
            match = self._build_match(
                best_spec,
                weight=best_weight,
                verified=True,
                text=ocr_text,
                timestamp=now,
                has_next=best_has_next,
                previous_page=prev_name,
                snapshot=snapshot,
                current_task=eff_task,
            )
        elif prev_name in ("loading_race", "racing"):
            racing_spec = self.registry.get("racing") or PageSpec(name="racing")
            match = self._build_match(
                racing_spec,
                weight=1,
                verified=True,
                text=ocr_text,
                timestamp=now,
                has_next=False,
                previous_page=prev_name,
                snapshot=snapshot,
                current_task=eff_task,
            )
        else:
            empty_spec = self.registry.get("empty") or PageSpec(name="empty")
            match = self._build_match(
                empty_spec,
                weight=0,
                verified=False,
                text=ocr_text,
                timestamp=now,
                has_next=False,
                previous_page=prev_name,
                snapshot=snapshot,
                current_task=eff_task,
            )

        self._commit_match(match, snapshot=snapshot)
        return match

    def _commit_match(self, match: PageMatch, *, snapshot: Any = None) -> None:
        self.last_match = match
        self.stack.push(match.name)
        if match.name == "empty":
            self._empty_streak += 1
            if (
                self.incident_recorder is not None
                and self._empty_streak == self.empty_incident_threshold
            ):
                self.incident_recorder.record(
                    IncidentSnapshot(
                        timestamp=match.timestamp,
                        reason="repeated_unknown_page",
                        page_name=match.name,
                        page_stack=self.stack.items(),
                        ocr_text=match.text[:1000],
                    ),
                    frame_snapshot=snapshot,
                )
        else:
            self._empty_streak = 0

        if self.on_page is not None:
            self.on_page(match)
