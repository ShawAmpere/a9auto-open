"""Page registry, finite-state recognizer, page stack, and incident recorder."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

from a9auto.domain.models import IncidentSnapshot, PageMatch, PageSpec

logger = logging.getLogger(__name__)

_SIMPLE_VERIFY_RULES: dict[str, str] = {
    "world_series": "is_mp1",
    "season_series": "is_mp2",
    "carhunt": "is_carhunt_page",
    "car_info": "is_car_info",
    "select_car": "is_select_car",
    "coop_series": "is_mp3",
}

_CROP_VERIFY_SPECS: dict[str, tuple[tuple[int, int, int, int], tuple[str, ...]]] = {
    "career_start_6": ((266, 932, 477, 990), ("/18",)),
    "spotlight_event": ((169, 608, 384, 656), ("需要",)),
    "spotlight_event_start": ((109, 916, 248, 945), ("最佳",)),
    "special_hunt": ((350, 890, 540, 940), ("完成",)),
    "special_hunt_start": ((350, 950, 508, 1019), ("完成",)),
    "showroom": ((320, 920, 600, 974), ("完成",)),
    "showroom_start": ((100, 920, 400, 974), ("完成",)),
}

_CONTINUE_VERIFY_CROPS: tuple[tuple[int, int, int, int], ...] = (
    (1524, 907, 1821, 984),
    (1386, 888, 1715, 960),
)
_CONTINUE_VERIFY_TOKENS: tuple[str, ...] = ("继续", "领取", "加油")

_HOME_ZH_RE = re.compile(r"主页|集结通行证|每日赛事|特殊赛事|多人游戏")
_HOME_EN_RE = re.compile(r"HOME|UNITE PASS|DAILY EVENTS|SPECIAL EVENTS|MULTIPLAYER")


def in_home_text(text: str) -> bool:
    """Return True if OCR text contains at least two distinct home-bar markers."""
    if not text:
        return False
    zh = set(_HOME_ZH_RE.findall(text))
    en = set(_HOME_EN_RE.findall(text))
    return max(len(zh), len(en)) >= 2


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
    ) -> None:
        specs = list(pages) if pages is not None else []
        if not any(spec.name == "empty" for spec in specs):
            specs.insert(0, PageSpec(name="empty", class_name="Empty", doc="Empty"))
        self._ordered: list[PageSpec] = specs
        self._by_name: dict[str, PageSpec] = {spec.name: spec for spec in specs}
        self.unregistered_page_ids = tuple(unregistered_page_ids)
        self.task_dispatch_pages = frozenset(task_dispatch_pages)
        self.force_task_dispatch_pages = frozenset(force_task_dispatch_pages)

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
        )

    def get(self, name: str) -> PageSpec | None:
        return self._by_name.get(name)

    def all_specs(self) -> list[PageSpec]:
        return list(self._ordered)

    def __len__(self) -> int:
        return len(self._ordered)


def _ocr_read_crop(ocr: Any, snapshot: Any, crop: tuple[int, int, int, int]) -> str:
    """Read a single-line crop from either OcrEngine.read_region or mock _get_text."""
    if ocr is None:
        return ""
    read_region = getattr(ocr, "read_region", None)
    if callable(read_region):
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
            return str(get_text(crop=crop, replace=True, line_type="SINGLE_LINE", snapshot=snapshot) or "")
        except TypeError:
            return str(get_text(crop=crop, replace=True, line_type="SINGLE_LINE") or "")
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


def _ocr_check_rule(ocr: Any, rule_name: str, snapshot: Any) -> bool:
    """Invoke an OCR boolean predicate rule cleanly."""
    if ocr is None:
        return False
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
    """Evaluates page weights + hot_page verification against shared FrameSnapshot."""

    def __init__(
        self,
        registry: PageRegistry | None = None,
        *,
        ocr: Any = None,
        stack_capacity: int = 10,
        incident_recorder: IncidentRecorder | None = None,
        dynamic_features: Mapping[str, Callable[[], str]] | None = None,
        on_page: Callable[[PageMatch], Any] | None = None,
        clock: Callable[[], float] = time.time,
        empty_incident_threshold: int = 10,
    ) -> None:
        self.registry = registry if registry is not None else PageRegistry.from_yaml()
        self.ocr = ocr
        self.stack = PageStack(maxlen=stack_capacity)
        self.incident_recorder = incident_recorder
        self.dynamic_features: dict[str, Callable[[], str]] = dict(dynamic_features or {})
        self.on_page = on_page
        self.clock = clock
        self.empty_incident_threshold = max(1, int(empty_incident_threshold))
        self.last_match: PageMatch | None = None
        self._empty_streak = 0

    def _resolve_feature(self, spec: PageSpec) -> str:
        if spec.dynamic_feature:
            getter = self.dynamic_features.get(spec.dynamic_feature)
            if callable(getter):
                return str(getter() or "")
        return spec.feature

    def _pattern_counts(self, spec: PageSpec, text: str) -> tuple[int, int]:
        en_pat = self._resolve_feature(spec)
        zh_pat = spec.feature_zh
        en_count = len(re.findall(en_pat, text)) if en_pat else 0
        zh_count = len(re.findall(zh_pat, text)) if zh_pat else 0
        return en_count, zh_count

    def calc_weight(self, spec: PageSpec, text: str) -> tuple[int, bool]:
        """Compute `(weight, has_next)` for `spec` against full-frame OCR text."""
        n = spec.name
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
        if n == "career":
            return (10 if in_home_text(text) and has("快速比赛", "QUICK") else 0), False
        if n == "multi_player":
            return (10 if in_home_text(text) and has("分屏", "SCREEN") else 0), False
        if n == "next_button_page":
            has_next = not has(
                "FLAGS", "NEXT FREE", "NEXT MILESTONE", "NEXT PACK", "TOTAL CREDITS"
            ) and has("NEXT", "继续")
            return (10 if has_next else 0), has_next
        if n == "vip_reward":
            if has("ENDS IN", "剩余时间"):
                return 0, False
            a, b = self._pattern_counts(spec, text)
            return (10 if (a or b) else 0), False
        if n == "race_results":
            if has("WIN THE RACE"):
                return 0, False
            if has("RACE RESULTS"):
                return 10, False
            return max(self._pattern_counts(spec, text)), False
        if n == "race_score":
            if has("WIN THE RACE"):
                return 0, False
            if has("WINNER") or ("获胜者" in text and "你的排名" in text):
                return 10, False
            return max(self._pattern_counts(spec, text)), False
        if n == "race_reward":
            if has("WIN THE RACE", "ENDS IN", "俱乐部奖励"):
                return 0, False
            if has("RACE REWARDS", "THESE REWARDS", "比赛奖励", "比赛结果") or re.search(
                r"比赛.*奖励", text
            ):
                return 10, False

        a, b = self._pattern_counts(spec, text)
        weight = max(a, b) if spec.part_match else (10 if (a or b) else 0)
        return weight, False

    def verify_page(self, spec: PageSpec, snapshot: Any = None) -> bool:
        """Run fast crop/rule verification for a hot page or native verify override."""
        if spec.name in _SIMPLE_VERIFY_RULES:
            return _ocr_check_rule(self.ocr, _SIMPLE_VERIFY_RULES[spec.name], snapshot)
        if spec.name in _CROP_VERIFY_SPECS:
            crop, tokens = _CROP_VERIFY_SPECS[spec.name]
            text = _ocr_read_crop(self.ocr, snapshot, crop)
            return any(tok in text for tok in tokens)
        if spec.name == "continue_page":
            for crop in _CONTINUE_VERIFY_CROPS:
                text = _ocr_read_crop(self.ocr, snapshot, crop)
                if any(tok in text for tok in _CONTINUE_VERIFY_TOKENS):
                    return True
            return False
        if "verify" in spec.native_overrides:
            # Fail closed for unverified native overrides
            return False
        return True

    def verify_hot_page(self, snapshot: Any = None) -> PageMatch | None:
        """Fast-path verify if the last recognized hot_page is still active."""
        if self.last_match is None or not self.last_match.spec.hot_page:
            return None
        spec = self.last_match.spec
        if self.verify_page(spec, snapshot=snapshot):
            now = self.clock()
            match = PageMatch(
                name=spec.name,
                spec=spec,
                weight=10,
                verified=True,
                text="",
                timestamp=now,
                has_next=False,
                previous_page=self.last_match.name,
            )
            self._commit_match(match, snapshot=snapshot)
            return match
        return None

    def identify(
        self,
        *,
        snapshot: Any = None,
        text: str | None = None,
        next_page: str | None = None,
        check_hot_page: bool = True,
    ) -> PageMatch:
        """Recognize the current game page from a FrameSnapshot and/or OCR text."""
        if check_hot_page and text is None and next_page is None and snapshot is not None:
            hot = self.verify_hot_page(snapshot=snapshot)
            if hot is not None:
                return hot

        ocr_text = text if text is not None else _ocr_read_full(self.ocr, snapshot)
        prev_name = self.last_match.name if self.last_match is not None else None
        now = self.clock()

        candidates: list[tuple[int, PageSpec, bool]] = []
        for spec in self.registry.all_specs():
            if spec.name == "empty":
                continue
            if next_page and spec.name == next_page:
                candidates.append((10, spec, False))
                continue
            weight, has_next = self.calc_weight(spec, ocr_text)
            if weight > 0:
                candidates.append((weight, spec, has_next))

        if candidates:
            # Stable tie-breaking follows YAML/native publication order
            best_weight, best_spec, best_has_next = max(
                candidates, key=lambda item: item[0]
            )
            match = PageMatch(
                name=best_spec.name,
                spec=best_spec,
                weight=best_weight,
                verified=True,
                text=ocr_text,
                timestamp=now,
                has_next=best_has_next,
                previous_page=prev_name,
            )
        elif prev_name in ("loading_race", "racing"):
            racing_spec = self.registry.get("racing") or PageSpec(name="racing")
            match = PageMatch(
                name="racing",
                spec=racing_spec,
                weight=1,
                verified=True,
                text=ocr_text,
                timestamp=now,
                has_next=False,
                previous_page=prev_name,
            )
        else:
            empty_spec = self.registry.get("empty") or PageSpec(name="empty")
            match = PageMatch(
                name="empty",
                spec=empty_spec,
                weight=0,
                verified=False,
                text=ocr_text,
                timestamp=now,
                has_next=False,
                previous_page=prev_name,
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
