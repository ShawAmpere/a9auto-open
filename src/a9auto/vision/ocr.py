"""Pure RapidOCR (ONNX Runtime) engine with YAML-driven rules and FrameSnapshot reuse.

Guarantees:
- Pure `rapidocr-onnxruntime` backend (ONNX Runtime only, zero proprietary native binaries).
- Supports external `models/` directory or package-bundled RapidOCR models.
- Lazy model loading + injectable `recognizer` for fast offline unit tests.
- Reuses immutable `FrameSnapshot` instances with per-snapshot ROI caching
  (never triggers redundant screenshots across multi-rule evaluations).
- Strict white-text threshold (`pixel > 210`) and Canny edge density pre-check.
- Fixes legacy progress regex bug (`路程 100%` -> `100`, not `10`).
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from a9auto.capture.wgc import FrameProvider, FrameSnapshot

logger = logging.getLogger(__name__)

SINGLE_LINE = "SINGLE_LINE"
MULTI_LINE = "MULTI_LINE"

DEFAULT_WHITE_THRESHOLD = 210
DEFAULT_EDGE_THRESHOLD = 0.1

NORMAL_PROGRESS_CROP = (220, 110, 416, 150)
GAUNTLET_PROGRESS_CROP = (188, 38, 403, 77)
BOUNTY_PROGRESS_CROP = (159, 88, 372, 132)
DISTANCE_CROP = (190, 40, 392, 77)

DEFAULT_TRACK_LOCATIONS: tuple[str, ...] = (
    "旧金山",
    "苏格兰",
    "上海",
    "开罗",
    "美国中西部",
    "罗马",
    "喜马拉雅",
    "加勒比海",
    "大阪",
    "纽约",
    "内华达",
    "奥克兰",
    "布宜诺斯",
    "格陵兰",
    "巴黎",
    "托斯卡纳",
    "挪威",
    "新加坡",
    "芝加哥",
    "圣地亚哥",
)

# Normalize English or shorthand mode keys to canonical Chinese mode keys in ocr.yaml.
_MODE_ALIASES: dict[str, str] = {
    "mp1": "多人一",
    "mp1_zh": "多人一",
    "mp2": "多人二",
    "mp2_zh": "多人二",
    "mp3": "多人三",
    "mp3_zh": "多人三",
    "car_hunt": "寻车",
    "car_hunt_zh": "寻车",
    "carhunt": "寻车",
    "special_hunt": "特殊寻车",
    "special_hunt_zh": "特殊寻车",
    "showroom": "SHOWROOM",
    "showroom_zh": "SHOWROOM",
    "career": "生涯",
    "career_zh": "生涯",
    "gauntlet": "擂台",
    "gauntlet_zh": "擂台",
    "bounty": "赏金竞速",
    "bounty_racing": "赏金竞速",
    "bounty_racing_zh": "赏金竞速",
    "spotlight": "聚光灯",
    "spotlight_zh": "聚光灯",
    "custom": "自定义",
    "custom_event": "自定义",
    "custom_event_zh": "自定义",
}

_DIVISIONS_ZH: dict[str, str] = {
    "BRONZE": "青铜",
    "SILVER": "白银",
    "GOLD": "黄金",
    "PLATINUM": "铂金",
    "CHAMPION": "冠军",
    "LEGEND": "传奇",
    "青铜": "青铜",
    "白银": "白银",
    "黄金": "黄金",
    "铂金": "铂金",
    "冠军": "冠军",
    "传奇": "传奇",
}

SHOWROOM_FEATURE_CAR_MAPPING: dict[str, str] = {
    "ASTON": "Aston Martin V12",
    "BMW": "BMW i8",
    "VOLKS": "Volkswagen W12",
    "FKP": "Sian FKP 37",
    "DEZ": "Renault Dezir",
    "Tre": "Renault TreZor",
    "CIV": "Honda Civic Type-R",
    "PROJECT": "Infiniti Project Black",
    "SAL": "SALEEN S1",
    "RS": "Renault RS.01",
    "EM": "LOTUS EMIRA",
    "MONZA": "Ferrari Monza SP1",
    "EP9": "EP9",
    "NAGA": "BOLWELL MK X NAGARI500",
    "CON": "Lamborghini Miura Concept",
}


def _extract_config_feature(
    config: Any,
    section_en: str,
    section_zh: str,
    key_en: str = "page_feature",
    key_zh: str = "feature",
) -> str:
    """Resolve a page feature string from either a typed AppConfig or legacy dict."""
    if config is None:
        return ""
    if isinstance(config, Mapping):
        sec = config.get(section_en) or config.get(section_zh)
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


def _normalize_mode(mode: str | None) -> str | None:
    if mode is None:
        return None
    stripped = mode.strip()
    return _MODE_ALIASES.get(stripped.lower(), stripped)


def _to_grayscale_array(image: Any, *, color_order: str = "BGR") -> Any:
    """Convert a numpy array (BGR/RGB/gray) or PIL Image to a 2D uint8 grayscale array."""
    import numpy as np

    if not isinstance(image, np.ndarray):
        # Assume PIL Image
        return np.asarray(image.convert("L"), dtype=np.uint8)
    if image.ndim == 2:
        return image.astype(np.uint8, copy=False)
    if image.ndim == 3 and image.shape[2] >= 3:
        try:
            import cv2

            code = cv2.COLOR_BGR2GRAY if color_order == "BGR" else cv2.COLOR_RGB2GRAY
            return cv2.cvtColor(image[:, :, :3], code)
        except ImportError:
            arr = image[:, :, :3].astype(np.float32)
            if color_order == "BGR":
                gray = 0.114 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.299 * arr[:, :, 2]
            else:
                gray = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
            return np.clip(gray, 0, 255).astype(np.uint8)
    raise ValueError(f"Unsupported image shape for grayscale conversion: {image.shape}")


def extract_white_text(
    image: Any,
    threshold: int = DEFAULT_WHITE_THRESHOLD,
    *,
    color_order: str = "BGR",
) -> Any:
    """Extract bright white text pixels using strict `pixel > threshold` binarization.

    Returns a 2D uint8 binary grayscale numpy array (255 where gray > threshold, else 0).
    Matches the native strict `>` comparison at default threshold 210.
    """
    import numpy as np

    gray = _to_grayscale_array(image, color_order=color_order)
    return np.where(gray > int(threshold), 255, 0).astype(np.uint8)


def convert_red2white(
    image: Any,
    red_threshold: int = 200,
    *,
    color_order: str = "BGR",
) -> Any:
    """Convert strong-red pixels (`R > red_threshold`) to white `(255,255,255)` and others to black."""
    import numpy as np

    arr = np.asarray(image, dtype=np.uint8)
    if arr.ndim == 2:
        mask = arr > int(red_threshold)
        return np.where(mask, 255, 0).astype(np.uint8)
    red_channel = arr[:, :, 2] if color_order == "BGR" else arr[:, :, 0]
    mask = red_channel > int(red_threshold)
    out = np.zeros_like(arr[:, :, :3], dtype=np.uint8)
    out[mask] = 255
    return out


def sample_rgb_1080p(snapshot: FrameSnapshot, x: int, y: int) -> tuple[int, int, int]:
    """Sample a single `(R, G, B)` pixel at 1920x1080 reference coordinates."""
    import numpy as np

    img = snapshot.image
    h, w = img.shape[:2]
    if w <= 0 or h <= 0:
        return (0, 0, 0)
    sx = min(w - 1, max(0, int(round(x * w / 1920.0))))
    sy = min(h - 1, max(0, int(round(y * h / 1080.0))))
    px = img[sy, sx]
    if isinstance(px, (int, float, np.integer, np.floating)):
        v = int(px)
        return (v, v, v)
    if snapshot.color_order == "BGR":
        return (int(px[2]), int(px[1]), int(px[0]))
    return (int(px[0]), int(px[1]), int(px[2]))


def is_black_screen(
    snapshot: FrameSnapshot | Any,
    *,
    threshold: int = 30,
    ratio: float = 0.98,
    crop_margin: float = 0.08,
    sample_size: tuple[int, int] = (80, 45),
) -> bool:
    """Return True if >= `ratio` (default 98%) of central sampled pixels have luminance <= `threshold` (30).

    Mirrors A9Auto `is_black_screen` (`crop(0.08..0.92)` -> `resize(80,45)` -> `L` -> `hist[:31] >= 0.98`).
    """
    import numpy as np

    if snapshot is None:
        return False
    if hasattr(snapshot, "image"):
        img = snapshot.image
        color_order = getattr(snapshot, "color_order", "BGR")
    else:
        img = np.asarray(snapshot)
        color_order = "BGR"

    if img.size == 0:
        return True
    h, w = img.shape[:2]
    x1 = int(w * crop_margin)
    y1 = int(h * crop_margin)
    x2 = int(w * (1.0 - crop_margin))
    y2 = int(h * (1.0 - crop_margin))
    roi = img[y1:y2, x1:x2] if (x2 > x1 and y2 > y1) else img
    gray = _to_grayscale_array(roi, color_order=color_order)
    sw, sh = int(sample_size[0]), int(sample_size[1])
    if gray.shape[1] != sw or gray.shape[0] != sh:
        try:
            import cv2

            gray = cv2.resize(gray, (sw, sh), interpolation=cv2.INTER_AREA)
        except ImportError:
            ys = np.linspace(0, max(0, gray.shape[0] - 1), sh).astype(int)
            xs = np.linspace(0, max(0, gray.shape[1] - 1), sw).astype(int)
            gray = gray[np.ix_(ys, xs)]
    if gray.size == 0:
        return True
    dark_fraction = float(np.count_nonzero(gray <= int(threshold))) / float(gray.size)
    return dark_fraction >= float(ratio)


def edge_density(image: Any, *, color_order: str = "BGR") -> float:
    """Return Canny edge density in `[0.0, 1.0]` for fast blank-ROI skipping."""
    import numpy as np

    gray = _to_grayscale_array(image, color_order=color_order)
    if gray.size == 0:
        return 0.0
    try:
        import cv2

        edges = cv2.Canny(gray, 50, 150)
        return float(np.count_nonzero(edges)) / float(edges.size)
    except ImportError:
        # Lightweight gradient fallback when cv2 is absent in minimal test environments.
        gx = np.abs(np.diff(gray.astype(np.int16), axis=1))
        gy = np.abs(np.diff(gray.astype(np.int16), axis=0))
        h = min(gx.shape[0], gy.shape[0])
        w = min(gx.shape[1], gy.shape[1])
        if h == 0 or w == 0:
            return 0.0
        mag = gx[:h, :w] + gy[:h, :w]
        return float(np.count_nonzero(mag > 50)) / float(h * w)


@dataclass(frozen=True)
class OcrRuleClause:
    """Single crop + accepted tokens + preprocessing options entry from `data/rules/ocr.yaml`."""

    crop: tuple[int, int, int, int]
    tokens: tuple[str, ...]
    single_line: bool = True
    grayscale: bool = False
    keep_white: bool = False
    invert: bool = False
    edge_check: bool = False
    edge_threshold: float = DEFAULT_EDGE_THRESHOLD
    replace_newlines: bool = True

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], default_edge_threshold: float = DEFAULT_EDGE_THRESHOLD) -> OcrRuleClause:
        raw_crop = data["crop"]
        crop = (int(raw_crop[0]), int(raw_crop[1]), int(raw_crop[2]), int(raw_crop[3]))
        tokens = tuple(str(t) for t in data.get("tokens", ()))
        opts = data.get("options") or {}
        line_type = str(opts.get("line_type", SINGLE_LINE)).upper()
        single_line = line_type != MULTI_LINE
        grayscale = str(opts.get("convert", "")).upper() == "L" or bool(opts.get("grayscale", False))
        return cls(
            crop=crop,
            tokens=tokens,
            single_line=single_line,
            grayscale=grayscale,
            keep_white=bool(opts.get("keep_white", False)),
            invert=bool(opts.get("invert", False)),
            edge_check=bool(opts.get("edge_check", False)),
            edge_threshold=float(opts.get("threshold", opts.get("edge_threshold", default_edge_threshold))),
            replace_newlines=bool(opts.get("replace", True)),
        )


@dataclass(frozen=True)
class OcrObservation:
    """Recorded ROI OCR evaluation for the Web UI Visual ROI Inspector."""

    name: str
    crop: tuple[int, int, int, int] | None
    text: str
    matched: bool | None
    timestamp: float
    frame_id: int = 0


def _discover_default_rules_path() -> Path | None:
    candidates = [
        Path.cwd() / "data" / "rules" / "ocr.yaml",
        Path(__file__).resolve().parents[3] / "data" / "rules" / "ocr.yaml",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _extract_texts_from_recognizer_output(output: Any) -> str:
    """Normalize outputs from RapidOCR (v1/v2/v3) or test doubles into a single string."""
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    if hasattr(output, "txts"):
        txts = output.txts
        if not txts:
            return ""
        return " ".join(str(t) for t in txts if t is not None)
    # RapidOCR (rapidocr-onnxruntime) returns (result_list, elapse_info)
    if isinstance(output, tuple) and len(output) == 2:
        first = output[0]
        if first is None:
            return ""
        if isinstance(first, str):
            return first
        if isinstance(first, list):
            parts: list[str] = []
            for item in first:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, (list, tuple)):
                    # Det+Rec item: [box, text, score]; Rec-only item: [text, score]
                    if len(item) >= 2 and isinstance(item[1], str):
                        parts.append(item[1])
                    elif len(item) >= 1 and isinstance(item[0], str):
                        parts.append(item[0])
            return " ".join(parts)
    if isinstance(output, list):
        parts = []
        for item in output:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, (list, tuple)):
                if len(item) >= 2 and isinstance(item[1], str):
                    parts.append(item[1])
                elif len(item) >= 1 and isinstance(item[0], str):
                    parts.append(item[0])
        return " ".join(parts)
    return str(output)


def _find_model_file(models_dir: Path, patterns: Sequence[str]) -> str | None:
    for pattern in patterns:
        matches = sorted(models_dir.glob(pattern))
        if matches:
            return str(matches[0])
    return None


class OcrEngine:
    """RapidOCR-based vision engine with YAML rules, snapshot reuse, and ROI tracking."""

    def __init__(
        self,
        *,
        rules_path: Path | str | None = None,
        models_dir: Path | str | None = None,
        recognizer: Callable[..., Any] | None = None,
        frame_provider: FrameProvider | Callable[[], FrameSnapshot | None] | None = None,
        config: Any = None,
        white_threshold: int = DEFAULT_WHITE_THRESHOLD,
        edge_threshold: float = DEFAULT_EDGE_THRESHOLD,
        stop_event: threading.Event | None = None,
        max_cache_entries: int = 256,
        max_observations: int = 128,
    ) -> None:
        self.models_dir = Path(models_dir) if models_dir is not None else None
        self._recognizer = recognizer
        self.frame_provider = frame_provider
        self.config = config
        self.white_threshold = int(white_threshold)
        self.edge_threshold = float(edge_threshold)
        self.stop_event = stop_event
        self._max_cache_entries = max(16, int(max_cache_entries))
        self._max_observations = max(16, int(max_observations))

        self._lock = threading.RLock()
        self._cache: OrderedDict[tuple[Any, ...], str] = OrderedDict()
        self._observations: list[OcrObservation] = []

        self.raw_config: dict[str, Any] = {}
        self.rules: dict[str, tuple[OcrRuleClause, ...]] = {}
        self.track_locations: tuple[str, ...] = DEFAULT_TRACK_LOCATIONS
        self.progress_regex: re.Pattern[str] = re.compile(r"路程.*?(\d{1,3})")
        self.progress_crops: dict[str, tuple[int, int, int, int]] = {
            "normal": NORMAL_PROGRESS_CROP,
            "gauntlet": GAUNTLET_PROGRESS_CROP,
            "bounty": BOUNTY_PROGRESS_CROP,
        }
        self.progress_mode_crops: dict[str, tuple[str, ...]] = {
            "赏金竞速": ("bounty",),
            "擂台": ("gauntlet",),
            "多人一": ("normal",),
            "多人二": ("normal",),
            "特殊寻车": ("normal",),
            "寻车": ("normal",),
            "SHOWROOM": ("normal",),
            "生涯": ("normal",),
            "default": ("normal", "gauntlet", "bounty"),
        }
        self.distance_crop: tuple[int, int, int, int] = DISTANCE_CROP
        self.distance_require_token: str = "M"
        self.distance_regex: re.Pattern[str] = re.compile(r"(\d+)")

        resolved_rules = Path(rules_path) if rules_path is not None else _discover_default_rules_path()
        if resolved_rules is not None and resolved_rules.is_file():
            self.load_rules(resolved_rules)

    def load_rules(self, path: Path | str) -> None:
        """Load OCR crops, thresholds, and predicate rules from `data/rules/ocr.yaml`."""
        import yaml

        yaml_path = Path(path)
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
        self.raw_config = data

        if "white_threshold" in data:
            self.white_threshold = int(data["white_threshold"])
        if "edge_threshold" in data:
            self.edge_threshold = float(data["edge_threshold"])

        progress_cfg = data.get("progress") or {}
        if "regex" in progress_cfg:
            self.progress_regex = re.compile(str(progress_cfg["regex"]))
        if "crops" in progress_cfg:
            self.progress_crops = {
                str(k): (int(v[0]), int(v[1]), int(v[2]), int(v[3]))
                for k, v in progress_cfg["crops"].items()
            }
        if "mode_crops" in progress_cfg:
            self.progress_mode_crops = {
                str(k): tuple(str(name) for name in v)
                for k, v in progress_cfg["mode_crops"].items()
            }

        distance_cfg = data.get("distance") or {}
        if "crop" in distance_cfg:
            c = distance_cfg["crop"]
            self.distance_crop = (int(c[0]), int(c[1]), int(c[2]), int(c[3]))
        if "require_token" in distance_cfg:
            self.distance_require_token = str(distance_cfg["require_token"])
        if "regex" in distance_cfg:
            self.distance_regex = re.compile(str(distance_cfg["regex"]))

        track_cfg = data.get("track") or {}
        if "locations" in track_cfg:
            self.track_locations = tuple(str(loc) for loc in track_cfg["locations"])

        loaded_rules: dict[str, tuple[OcrRuleClause, ...]] = {}
        for name, clause_list in (data.get("rules") or {}).items():
            clauses = tuple(
                OcrRuleClause.from_dict(item, default_edge_threshold=self.edge_threshold)
                for item in (clause_list or ())
            )
            loaded_rules[str(name)] = clauses
        self.rules = loaded_rules
        logger.debug("Loaded %d OCR rules from %s", len(self.rules), yaml_path)

    def _ensure_recognizer(self) -> Callable[..., Any]:
        if self._recognizer is not None:
            return self._recognizer
        with self._lock:
            if self._recognizer is not None:
                return self._recognizer
            try:
                from rapidocr_onnxruntime import RapidOCR
            except ImportError as exc:
                raise RuntimeError(
                    "rapidocr-onnxruntime is required for live OCR: pip install rapidocr-onnxruntime"
                ) from exc

            kwargs: dict[str, Any] = {}
            models_dir = self.models_dir
            if models_dir is None:
                try:
                    from a9auto.config import resolve_project_root

                    candidate = resolve_project_root() / "models"
                    if candidate.is_dir():
                        models_dir = candidate
                except Exception:
                    pass

            if models_dir is not None and models_dir.is_dir():
                det_path = _find_model_file(models_dir, ("*det*.onnx",))
                rec_path = _find_model_file(models_dir, ("*rec*.onnx",))
                cls_path = _find_model_file(models_dir, ("*cls*.onnx",))
                keys_path = _find_model_file(models_dir, ("*keys*.txt", "*dict*.txt"))
                if det_path:
                    kwargs["det_model_path"] = det_path
                if rec_path:
                    kwargs["rec_model_path"] = rec_path
                if cls_path:
                    kwargs["cls_model_path"] = cls_path
                if keys_path:
                    kwargs["rec_keys_path"] = keys_path
                logger.info("Initializing RapidOCR with external models_dir=%s (%s)", models_dir, list(kwargs.keys()))
            else:
                logger.info("Initializing RapidOCR with package-bundled ONNX models")

            self._recognizer = RapidOCR(**kwargs)
            return self._recognizer

    def _acquire_snapshot(self, snapshot: FrameSnapshot | None) -> FrameSnapshot:
        if snapshot is not None:
            return snapshot
        if self.frame_provider is None:
            raise RuntimeError("OcrEngine requires either an explicit `snapshot` or a configured `frame_provider`")
        if hasattr(self.frame_provider, "get_snapshot"):
            snap = self.frame_provider.get_snapshot()
        else:
            snap = self.frame_provider()
        if snap is None:
            raise RuntimeError("FrameProvider returned no snapshot")
        return snap

    @staticmethod
    def has_text(image: Any, threshold: float = DEFAULT_EDGE_THRESHOLD) -> float:
        """Compute Canny edge density for an image/ROI (retaining `threshold` signature)."""
        _ = threshold
        return edge_density(image)

    @staticmethod
    def make_white_transparent(image: Any, threshold: int = DEFAULT_WHITE_THRESHOLD) -> Any:
        """Extract white text pixels (`gray > threshold` -> 255 else 0)."""
        return extract_white_text(image, threshold=threshold)

    @staticmethod
    def is_white_enough(pixel: Any, threshold: int = 245) -> bool:
        """Return True if pixel value (scalar or RGB tuple) is strictly above `threshold`."""
        if isinstance(pixel, (tuple, list)):
            return all(int(value) > int(threshold) for value in pixel[:3])
        return int(pixel) > int(threshold)

    @staticmethod
    def convert_red2white(
        image: Any,
        red_threshold: int = 200,
        *,
        color_order: str = "BGR",
    ) -> Any:
        """Convert strong-red text pixels to white on a black background."""
        return convert_red2white(image, red_threshold=red_threshold, color_order=color_order)

    def _record_observation(
        self,
        name: str,
        crop: tuple[int, int, int, int] | None,
        text: str,
        matched: bool | None,
        frame_id: int,
    ) -> None:
        obs = OcrObservation(
            name=name,
            crop=crop,
            text=text,
            matched=matched,
            timestamp=time.monotonic(),
            frame_id=frame_id,
        )
        with self._lock:
            self._observations.append(obs)
            if len(self._observations) > self._max_observations:
                del self._observations[: len(self._observations) - self._max_observations]

    def get_recent_observations(self, *, frame_id: int | None = None) -> list[OcrObservation]:
        with self._lock:
            if frame_id is None:
                return list(self._observations)
            return [obs for obs in self._observations if obs.frame_id == frame_id]

    def clear_recent_observations(self) -> None:
        with self._lock:
            self._observations.clear()

    def _preprocess_roi(
        self,
        roi: Any,
        *,
        color_order: str,
        grayscale: bool,
        invert: bool,
        keep_white: bool,
        white_threshold: int,
    ) -> Any:
        import numpy as np

        img = roi
        if grayscale or keep_white:
            img = _to_grayscale_array(img, color_order=color_order)
        if invert:
            img = (255 - img).astype(np.uint8)
        if keep_white:
            img = extract_white_text(img, threshold=white_threshold, color_order=color_order)
        return img

    def read_region(
        self,
        snapshot: FrameSnapshot | None = None,
        crop: Sequence[int] | None = None,
        *,
        single_line: bool = True,
        grayscale: bool = False,
        keep_white: bool = False,
        white_threshold: int | None = None,
        invert: bool = False,
        edge_check: bool = False,
        edge_threshold: float | None = None,
        replace_newlines: bool = True,
        record_name: str | None = None,
    ) -> str:
        """Run OCR on a full `FrameSnapshot` or a 1920x1080 reference `crop` rect."""
        if self.stop_event is not None and self.stop_event.is_set():
            raise InterruptedError("OCR stop requested")

        snap = self._acquire_snapshot(snapshot)
        crop_tuple = (
            (int(crop[0]), int(crop[1]), int(crop[2]), int(crop[3])) if crop is not None else None
        )
        eff_white = self.white_threshold if white_threshold is None else int(white_threshold)
        eff_edge = self.edge_threshold if edge_threshold is None else float(edge_threshold)

        snap_key = ("id", snap.frame_id) if snap.frame_id else ("obj", id(snap))
        cache_key = (
            snap_key,
            crop_tuple,
            single_line,
            grayscale,
            keep_white,
            eff_white if keep_white else 0,
            invert,
            edge_check,
            eff_edge if edge_check else 0.0,
            replace_newlines,
        )
        with self._lock:
            if cache_key in self._cache:
                text = self._cache[cache_key]
                self._cache.move_to_end(cache_key)
                if record_name:
                    self._record_observation(record_name, crop_tuple, text, None, snap.frame_id)
                return text

        roi = snap.crop_1080p(crop_tuple) if crop_tuple is not None else snap.image
        if roi.size == 0:
            return ""

        processed = self._preprocess_roi(
            roi,
            color_order=snap.color_order,
            grayscale=grayscale,
            invert=invert,
            keep_white=keep_white,
            white_threshold=eff_white,
        )

        if crop_tuple is not None and edge_check:
            density = edge_density(processed, color_order=snap.color_order)
            if density < eff_edge:
                text = ""
                with self._lock:
                    self._cache[cache_key] = text
                    if len(self._cache) > self._max_cache_entries:
                        self._cache.popitem(last=False)
                if record_name:
                    self._record_observation(record_name, crop_tuple, text, False, snap.frame_id)
                return text

        recognizer = self._ensure_recognizer()
        use_det = not single_line
        raw_out = self._invoke_recognizer(recognizer, processed, use_det=use_det)
        text = _extract_texts_from_recognizer_output(raw_out)
        if replace_newlines:
            text = text.replace("\n", " ")

        with self._lock:
            self._cache[cache_key] = text
            if len(self._cache) > self._max_cache_entries:
                self._cache.popitem(last=False)

        if record_name:
            self._record_observation(record_name, crop_tuple, text, None, snap.frame_id)
        return text

    @staticmethod
    def _invoke_recognizer(recognizer: Callable[..., Any], image: Any, *, use_det: bool) -> Any:
        try:
            return recognizer(image, use_det=use_det, use_cls=False, use_rec=True)
        except TypeError:
            try:
                return recognizer(image, use_det=use_det, use_rec=True)
            except TypeError:
                return recognizer(image)

    def get_text(
        self,
        snapshot: FrameSnapshot | None = None,
        crop: Sequence[int] | None = None,
        **opts: Any,
    ) -> str:
        """Flexible alias compatible with engine callers passing legacy/YAML option names."""
        line_type = str(opts.pop("line_type", MULTI_LINE if crop is None else SINGLE_LINE)).upper()
        single_line = opts.pop("single_line", line_type != MULTI_LINE)
        convert = str(opts.pop("convert", "")).upper()
        grayscale = opts.pop("grayscale", convert == "L")
        replace_newlines = opts.pop("replace_newlines", opts.pop("replace", True))
        keep_white = bool(opts.pop("keep_white", False))
        invert = bool(opts.pop("invert", False))
        edge_check = bool(opts.pop("edge_check", False))
        edge_threshold = opts.pop("edge_threshold", opts.pop("threshold", None))
        white_threshold = opts.pop("white_threshold", None)
        record_name = opts.pop("record_name", None)
        return self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=bool(single_line),
            grayscale=bool(grayscale),
            keep_white=keep_white,
            white_threshold=white_threshold,
            invert=invert,
            edge_check=edge_check,
            edge_threshold=edge_threshold,
            replace_newlines=bool(replace_newlines),
            record_name=record_name,
        )

    _get_text = get_text

    def get_full_text(self, snapshot: FrameSnapshot | None = None) -> str:
        """Full-frame multi-line OCR (`use_det=True`)."""
        return self.read_region(snapshot=snapshot, crop=None, single_line=False, record_name="full_frame")

    # ---- YAML-driven rule predicates ----

    def list_rules(self) -> list[str]:
        return sorted(self.rules.keys())

    def get_rule_clauses(self, rule_name: str) -> tuple[OcrRuleClause, ...]:
        return self.rules.get(rule_name, ())

    def evaluate_rule(
        self,
        rule_name: str,
        snapshot: FrameSnapshot | None = None,
    ) -> bool:
        """Evaluate a named rule from `data/rules/ocr.yaml` against a single FrameSnapshot."""
        clauses = self.rules.get(rule_name)
        if not clauses:
            raise KeyError(f"Unknown OCR rule: {rule_name!r}")
        snap = self._acquire_snapshot(snapshot)
        for clause in clauses:
            text = self.read_region(
                snapshot=snap,
                crop=clause.crop,
                single_line=clause.single_line,
                grayscale=clause.grayscale,
                keep_white=clause.keep_white,
                invert=clause.invert,
                edge_check=clause.edge_check,
                edge_threshold=clause.edge_threshold,
                replace_newlines=clause.replace_newlines,
            )
            matched = any(token in text for token in clause.tokens)
            self._record_observation(rule_name, clause.crop, text, matched, snap.frame_id)
            if matched:
                return True
        return False

    check_rule = evaluate_rule

    def __getattr__(self, name: str) -> Any:
        # Expose every rule in `data/rules/ocr.yaml` as a callable predicate method
        # (e.g., `ocr.is_mp1(snapshot)`, `ocr.is_ticket_page(snapshot)`).
        rules = self.__dict__.get("rules")
        if rules and name in rules:
            def _rule_method(snapshot: FrameSnapshot | None = None) -> bool:
                return self.evaluate_rule(name, snapshot=snapshot)

            _rule_method.__name__ = name
            return _rule_method
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    # ---- Dedicated game OCR methods ----

    def get_progress(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        mode: str | None = None,
    ) -> tuple[int, float]:
        """Read race completion percentage `0..100` (or `-1`) and elapsed seconds.

        Fixes the legacy `\\d{1,2}` truncation bug so `'路程 100%'` returns `100`.
        """
        started = time.monotonic()
        snap = self._acquire_snapshot(snapshot)
        norm_mode = _normalize_mode(mode)
        crop_keys = self.progress_mode_crops.get(
            norm_mode or "default",
            self.progress_mode_crops.get("default", ("normal", "gauntlet", "bounty")),
        )
        for key in crop_keys:
            crop = self.progress_crops.get(key)
            if crop is None:
                continue
            text = self.read_region(
                snapshot=snap,
                crop=crop,
                single_line=True,
                grayscale=True,
                replace_newlines=True,
                record_name=f"progress:{key}",
            )
            matches = self.progress_regex.findall(text)
            if matches:
                val = int(matches[0])
                if 0 <= val <= 100:
                    return val, time.monotonic() - started
        return -1, time.monotonic() - started

    def get_distance(self, snapshot: FrameSnapshot | None = None) -> tuple[int, float]:
        """Read race distance in meters (requires `'M'` token) and elapsed seconds."""
        started = time.monotonic()
        snap = self._acquire_snapshot(snapshot)
        text = self.read_region(
            snapshot=snap,
            crop=self.distance_crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="distance",
        ).replace(" ", "")
        if self.distance_require_token and self.distance_require_token not in text:
            return -1, time.monotonic() - started
        matches = self.distance_regex.findall(text)
        return (int(matches[0]) if matches else -1), time.monotonic() - started

    def detect_track(
        self,
        text: str,
        *,
        tracks: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Match recognized loading-screen text against track metadata with location gating."""
        if not text or not tracks:
            return None
        has_location = any(loc in text for loc in self.track_locations)
        for track in tracks:
            name = str(track.get("track_lite") or track.get("trackcn") or "")
            if not name:
                continue
            location = str(track.get("location") or "")
            if name in text and (not has_location or location in text):
                logger.info("Detected track: %s", track.get("trackcn", name))
                return dict(track)
        return None

    def get_track(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        mode: str,
        configured_track: str | None = None,
        tracks: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Recognize the current track on the loading screen, reusing one FrameSnapshot."""
        norm_mode = _normalize_mode(mode) or mode

        if configured_track:
            matched = self.detect_track(configured_track, tracks=tracks)
            if matched is not None:
                return matched

        track_cfg = self.raw_config.get("track") or {}
        special_modes = track_cfg.get("special_modes") or {
            "聚光灯": {"tracken": "Spotlight", "trackcn": "聚光灯", "location": "特赛"},
            "赏金竞速": {"tracken": "Bounty", "trackcn": "赏金竞速", "location": "特赛"},
        }
        if norm_mode in special_modes:
            return dict(special_modes[norm_mode])

        snap = self._acquire_snapshot(snapshot)
        mode_crops = track_cfg.get("mode_crops") or {}

        def _normalize_text(raw: str) -> str:
            return raw.replace("|", "").replace("  ", " ")

        def _read_crop(crop: Sequence[int], *, multi: bool = False, white: bool = False, tag: str = "track") -> str:
            return self.read_region(
                snapshot=snap,
                crop=crop,
                single_line=not multi,
                keep_white=white,
                replace_newlines=True,
                record_name=tag,
            )

        if norm_mode in mode_crops:
            entry = mode_crops[norm_mode]
            primary = entry.get("primary") or {}
            p_crop = primary.get("crop")
            p_multi = str(primary.get("line_type", SINGLE_LINE)).upper() == MULTI_LINE
            p_white = bool(primary.get("keep_white", False))
            first_text = _read_crop(p_crop, multi=p_multi, white=p_white, tag=f"track:{norm_mode}:primary")
            matched = self.detect_track(_normalize_text(first_text), tracks=tracks)
            if matched is not None:
                return matched

            fallback = entry.get("fallback_concat") or []
            if len(fallback) >= 2:
                if tuple(fallback[0]) == tuple(p_crop):
                    text1 = first_text
                else:
                    text1 = _read_crop(fallback[0], multi=False, white=p_white, tag=f"track:{norm_mode}:fb1")
                text2 = _read_crop(fallback[1], multi=False, white=p_white, tag=f"track:{norm_mode}:fb2")
                matched = self.detect_track(_normalize_text(text1.strip() + text2.strip()), tracks=tracks)
                if matched is not None:
                    return matched

            secondary = entry.get("secondary_crop")
            if secondary:
                sec_text = _read_crop(secondary, multi=False, white=p_white, tag=f"track:{norm_mode}:secondary")
                matched = self.detect_track(_normalize_text(sec_text), tracks=tracks)
                if matched is not None:
                    return matched
            return None

        # Built-in fallback if ocr.yaml was not loaded
        if norm_mode in ("多人一", "多人二", "多人三"):
            return self.detect_track(
                _normalize_text(_read_crop((1476, 85, 1884, 266), multi=True)),
                tracks=tracks,
            )
        if norm_mode == "擂台":
            return self.detect_track(_read_crop((205, 150, 600, 190)), tracks=tracks)
        if norm_mode in ("寻车", "自定义"):
            hit = self.detect_track(_read_crop((420, 1025, 800, 1070), white=True), tracks=tracks)
            if hit:
                return hit
            t1 = _read_crop((420, 995, 700, 1030), white=True)
            t2 = _read_crop((420, 1030, 700, 1065), white=True)
            hit = self.detect_track(_normalize_text(t1 + t2), tracks=tracks)
            if hit or norm_mode == "寻车":
                return hit
            return self.detect_track(_read_crop((85, 85, 700, 165), white=True), tracks=tracks)
        if norm_mode in ("特殊寻车", "SHOWROOM"):
            t1 = _read_crop((85, 85, 700, 165), white=True)
            hit = self.detect_track(t1, tracks=tracks)
            if hit:
                return hit
            t2 = _read_crop((85, 165, 700, 245), white=True)
            hit = self.detect_track(_normalize_text(t1.strip() + t2.strip()), tracks=tracks)
            if hit or norm_mode == "特殊寻车":
                return hit
            return self.detect_track(_read_crop((420, 1025, 800, 1070), white=True), tracks=tracks)
        if norm_mode == "生涯":
            hit = self.detect_track(_read_crop((30, 275, 700, 375), white=True), tracks=tracks)
            if hit:
                return hit
            t1 = _read_crop((30, 225, 700, 325), white=True)
            t2 = _read_crop((30, 325, 700, 425), white=True)
            return self.detect_track(_normalize_text(t1.strip() + t2.strip()), tracks=tracks)
        return None

    def get_touchdriver(self, snapshot: FrameSnapshot | None = None) -> int:
        """Return 1 if TouchDrive is ON, 0 if OFF, -1 if unrecognized."""
        cfg = self.raw_config.get("touchdriver") or {}
        crop = cfg.get("crop", (100, 160, 420, 220))
        on_tokens = cfg.get("on_tokens", ("ON", "开"))
        off_tokens = cfg.get("off_tokens", ("OFF", "关"))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="touchdriver",
        )
        if any(tok in text for tok in on_tokens):
            return 1
        if any(tok in text for tok in off_tokens):
            return 0
        return -1

    def get_car_name(self, snapshot: FrameSnapshot | None = None) -> str:
        """Read alphanumeric car name from the car selection/info banner."""
        extra = (self.raw_config.get("extra_crops") or {}).get("car_name") or {}
        crop = extra.get("crop", (300, 150, 750, 200))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            replace_newlines=True,
            record_name="car_name",
        )
        return "".join(ch for ch in text if ch.isalnum())

    def get_pos(self, snapshot: FrameSnapshot | None = None) -> int:
        """Read current race position (e.g. `1/8` -> `1`, or `-1` if unrecognized or > 8)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("pos") or {}
        crop = extra.get("crop", (220, 50, 420, 100))
        pattern = str(extra.get("regex", r"(\d)/\d"))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            replace_newlines=True,
            record_name="pos",
        )
        matches = re.findall(pattern, text)
        if not matches:
            return -1
        pos = int(matches[0])
        return pos if 1 <= pos <= 8 else -1

    def has_play_v2(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        retries: int = 2,
        retry_delay: float = 0.1,
    ) -> tuple[bool, str]:
        """Return `(is_play, recognized_text)` for the PLAY / 开始 button."""
        extra = (self.raw_config.get("extra_crops") or {}).get("play_button") or {}
        crop = extra.get("crop", (1600, 900, 1800, 950))
        pos_tokens = tuple(str(t).upper() for t in extra.get("positive_tokens", ("PLAY", "开始")))
        neg_tokens = tuple(str(t).upper() for t in extra.get("negative_tokens", ("SKIP", "BLUE", "跳过", "图纸")))

        attempts = 1 if snapshot is not None else max(1, int(retries))
        last_text = ""
        for attempt in range(attempts):
            raw = self.read_region(
                snapshot=snapshot,
                crop=crop,
                single_line=True,
                grayscale=True,
                replace_newlines=True,
                record_name="play_button",
            )
            last_text = raw
            text = raw.upper()
            if any(tok in text for tok in neg_tokens):
                return False, raw
            if any(tok in text for tok in pos_tokens) or ("PL" in text and "AY" in text):
                return True, raw
            if attempt + 1 < attempts and retry_delay > 0:
                time.sleep(retry_delay)
        return False, last_text

    def has_play(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        retries: int = 1,
        retry_delay: float = 0.1,
    ) -> bool:
        """Check whether the PLAY / 开始 button is active (excluding SKIP/BLUE/跳过/图纸)."""
        ok, _ = self.has_play_v2(snapshot=snapshot, retries=retries, retry_delay=retry_delay)
        return ok

    def has_next(self, snapshot: FrameSnapshot | None = None) -> bool:
        cfg = self.raw_config.get("next") or {}
        crop = cfg.get("crop", (1550, 910, 1760, 980))
        tokens = cfg.get("tokens", ("NEXT", "继续"))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="next",
        )
        return any(tok in text for tok in tokens)

    def is_race_result(self, snapshot: FrameSnapshot | None = None) -> bool:
        cfg = self.raw_config.get("race_result") or {}
        crop = cfg.get("crop", (166, 782, 760, 825))
        tokens = cfg.get("tokens", ("排名",))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="race_result",
        )
        return any(tok in text for tok in tokens)

    def has_daily_claim(self, snapshot: FrameSnapshot | None = None) -> bool:
        extra = (self.raw_config.get("extra_crops") or {}).get("daily_claim") or {}
        crop = extra.get("crop", (1500, 720, 1750, 800))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="daily_claim",
        )
        if "领取" in text or "CLAIM" in text.upper():
            return True
        return len(re.findall(r"C|L|A|I|M", text.upper())) >= 2

    def get_refill_time(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        text: str | None = None,
    ) -> int:
        """Parse bilingual fuel/ticket refill timer into total seconds, or `-1`."""
        source = text if text is not None else self.get_full_text(snapshot=snapshot)
        upper = source.upper()
        units = (
            (r"(\d+)\s*(?:H|小时)", 3600),
            (r"(\d+)\s*(?:M|分)", 60),
            (r"(\d+)\s*(?:S|秒)", 1),
        )
        total = 0
        found = False
        for pattern, mult in units:
            m = re.search(pattern, upper)
            if m:
                total += int(m.group(1)) * mult
                found = True
        return total if found else -1

    # ---- Fuel / gas & ticket detection ----

    def get_gas_state(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        text: str = "",
    ) -> int:
        """Return `1` if the selected car has fuel available, `0` otherwise."""
        snap = self._acquire_snapshot(snapshot)
        extra = self.raw_config.get("extra_crops") or {}

        play_text = text
        if not play_text:
            play_crop = (extra.get("play_button") or {}).get("crop", (1600, 900, 1800, 950))
            play_text = self.read_region(
                snapshot=snap,
                crop=play_crop,
                single_line=True,
                grayscale=True,
                replace_newlines=True,
                record_name="gas_play",
            )
        play_upper = play_text.upper()
        if "PLAY" in play_upper or "开始" in play_text:
            return 1
        if re.search(
            r"BRONZE|SILVER|GOLD|PLATINUM|SKIP|BLUE|KEY|青铜|白银|黄金|铂金|跳过|钥匙|图纸",
            play_upper,
        ):
            return 0

        gas_crop = (extra.get("gas_slot") or {}).get("crop", (720, 915, 900, 970))
        gas_text = self.read_region(
            snapshot=snap,
            crop=gas_crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="gas_slot",
        ).replace(" ", "")

        if "CON" in gas_text.upper() or "不消耗" in gas_text:
            return 1
        if "-" in gas_text or not gas_text:
            return 0

        frac = re.search(r"(\d+)/(\d+)", gas_text)
        if frac:
            refill_crop = (extra.get("gas_refilling") or {}).get("crop", (700, 860, 1060, 900))
            refill_text = self.read_region(
                snapshot=snap,
                crop=refill_crop,
                single_line=True,
                grayscale=True,
                replace_newlines=True,
                record_name="gas_refilling",
            ).upper()
            if "REFILLING" in refill_text or "补充" in refill_text:
                return 0
            btn_crop = (extra.get("gas_action_button") or {}).get("crop", (1550, 860, 1750, 980))
            btn_text = self.read_region(
                snapshot=snap,
                crop=btn_crop,
                single_line=True,
                grayscale=True,
                replace_newlines=True,
                record_name="gas_action_button",
            ).upper()
            if any(tok in btn_text for tok in ("SKIP", "BLUE", "KEY", "图纸", "钥匙", "跳过")):
                return 0
            return 1 if int(frac.group(1)) > 0 else 0

        digits = re.findall(r"\d+", gas_text)
        if digits:
            return 1 if int(digits[0]) > 0 else 0
        return 0

    def has_gas(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        text: str = "",
    ) -> bool:
        """Boolean wrapper over `get_gas_state` (`True` if fuel is available)."""
        return bool(self.get_gas_state(snapshot=snapshot, text=text))

    is_car_available = has_gas

    def get_left(self, snapshot: FrameSnapshot | None = None) -> int:
        """Read remaining `N/...` counter at `(1397, 741, 1781, 775)` (or `0`)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("left_generic") or {}
        crop = extra.get("crop", (1397, 741, 1781, 775))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="left_generic",
        )
        matches = re.findall(r"(\d+)/", text)
        return int(matches[0]) if matches else 0

    def get_showroom_ticket(self, snapshot: FrameSnapshot | None = None) -> int:
        """Read remaining Showroom tickets `N/...` at `(1665, 243, 1818, 285)` (or `0`)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("showroom_ticket") or {}
        crop = extra.get("crop", (1665, 243, 1818, 285))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="showroom_ticket",
        )
        matches = re.findall(r"(\d+)/", text)
        return int(matches[0]) if matches else 0

    def get_left_ticket(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        retries: int = 1,
        retry_delay: float = 0.1,
    ) -> int:
        """Read remaining free/ad ticket refills `N/10` at `(1100, 650, 1280, 677)` (or `0`)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("left_ticket") or {}
        crop = extra.get("crop", (1100, 650, 1280, 677))
        attempts = 1 if snapshot is not None else max(1, int(retries))
        text = ""
        for attempt in range(attempts):
            text = self.read_region(
                snapshot=snapshot,
                crop=crop,
                single_line=True,
                grayscale=True,
                replace_newlines=True,
                record_name="left_ticket",
            )
            if "/10" in text:
                break
            if attempt + 1 < attempts and retry_delay > 0:
                time.sleep(retry_delay)
        matches = re.findall(r"(\d+)/", text)
        return int(matches[0]) if matches else 0

    left_ticket = get_left_ticket

    def get_current_ticket(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        page_name: str = "tickets",
        retries: int = 1,
        retry_delay: float = 0.1,
    ) -> int:
        """Read current ticket count `N/10` on `tickets` or `car_info` page (or `0`)."""
        extras = self.raw_config.get("extra_crops") or {}
        if page_name == "tickets":
            crop = (extras.get("current_ticket_tickets") or {}).get("crop", (820, 354, 1149, 412))
        else:
            crop = (extras.get("current_ticket_car_info") or {}).get("crop", (1609, 243, 1803, 281))
        attempts = 1 if snapshot is not None else max(1, int(retries))
        text = ""
        for attempt in range(attempts):
            text = self.read_region(
                snapshot=snapshot,
                crop=crop,
                single_line=True,
                grayscale=True,
                replace_newlines=True,
                record_name=f"current_ticket:{page_name}",
            )
            if "/10" in text:
                break
            if attempt + 1 < attempts and retry_delay > 0:
                time.sleep(retry_delay)
        matches = re.findall(r"(\d+)/", text)
        return int(matches[0]) if matches else 0

    def get_left_gas(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        retries: int = 1,
        retry_delay: float = 0.1,
    ) -> int:
        """Read remaining gas refill count `0..10` across both refill dialog crops."""
        extra = (self.raw_config.get("extra_crops") or {}).get("left_gas") or {}
        crops = extra.get("crops") or ((879, 787, 1148, 818), (1129, 630, 1310, 660))
        attempts = 1 if snapshot is not None else max(1, int(retries))
        for crop in crops:
            for attempt in range(attempts):
                text = self.read_region(
                    snapshot=snapshot,
                    crop=crop,
                    single_line=True,
                    grayscale=True,
                    replace_newlines=True,
                    record_name="left_gas",
                )
                matches = re.findall(r"(\d+)/", text)
                if matches:
                    raw = matches[0]
                    val = int(raw)
                    if val > 100:
                        last2 = int(raw[-2:])
                        if last2 == 10:
                            return 10
                    elif 10 < val < 100:
                        return int(raw[:1])
                    elif 0 < val <= 10:
                        return val
                    return 0
                if attempt + 1 < attempts and retry_delay > 0:
                    time.sleep(retry_delay)
        return 0

    left_gas = get_left_gas

    def ad_countdown(self, snapshot: FrameSnapshot | None = None) -> int:
        """Read remaining ad countdown seconds at `(24, 1015, 65, 1051)` (or `0`)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("ad_countdown") or {}
        crop = extra.get("crop", (24, 1015, 65, 1051))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="ad_countdown",
        )
        matches = re.findall(r"\d+", text)
        return int(matches[0]) if matches else 0

    # ---- Division, stats, rewards, packs, events ----

    def get_division(self, snapshot: FrameSnapshot | None = None) -> str:
        """Read multiplayer league/division (`青铜`/`白银`/`黄金`/`铂金`/`冠军`/`传奇`, or `''`)."""
        import numpy as np

        snap = self._acquire_snapshot(snapshot)
        extra = (self.raw_config.get("extra_crops") or {}).get("division") or {}
        crop = tuple(int(v) for v in extra.get("crop", (735, 535, 1185, 655)))
        bright_thresh = int(extra.get("bright_threshold", 150))
        pattern = str(
            extra.get("regex", r"BRONZE|SILVER|GOLD|PLATINUM|CHAMPION|LEGEND|青铜|白银|黄金|铂金|冠军|传奇")
        )

        roi = snap.crop_1080p(crop)
        if roi.size > 0 and roi.ndim == 3 and roi.shape[2] >= 3:
            mask = (
                (roi[:, :, 0] > bright_thresh)
                & (roi[:, :, 1] > bright_thresh)
                & (roi[:, :, 2] > bright_thresh)
            )
            binary = np.where(mask, 255, 0).astype(np.uint8)
            recognizer = self._ensure_recognizer()
            raw_out = self._invoke_recognizer(recognizer, binary, use_det=False)
            text = _extract_texts_from_recognizer_output(raw_out).replace("\n", " ")
            hits = re.findall(pattern, text.upper())
            if hits:
                self._record_observation("division", crop, text, True, snap.frame_id)
                return _DIVISIONS_ZH.get(hits[0], hits[0])

        text = self.read_region(
            snapshot=snap,
            crop=crop,
            single_line=True,
            replace_newlines=True,
            record_name="division",
        )
        hits = re.findall(pattern, text.upper())
        if hits:
            return _DIVISIONS_ZH.get(hits[0], hits[0])
        return ""

    def get_pack_name(self, snapshot: FrameSnapshot | None = None) -> str:
        """Read card pack header at `(79, 90, 440, 183)` if it contains `'包'`, else `''`."""
        extra = (self.raw_config.get("extra_crops") or {}).get("pack_name") or {}
        crop = extra.get("crop", (79, 90, 440, 183))
        req = str(extra.get("require_token", "包"))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="pack_name",
        )
        return text if (not req or req in text) else ""

    def get_rating(self, snapshot: FrameSnapshot | None = None) -> int:
        """Read MP1 league rating on the World Series screen (or `0`)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("rating") or {}
        crop = extra.get("crop", (385, 555, 630, 610))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="rating",
        ).replace(",", "").replace(".", "")
        matches = re.findall(r"\d+", text)
        return int(matches[0]) if matches else 0

    def get_racescore_rating(self, snapshot: FrameSnapshot | None = None) -> int:
        """Read 4-digit post-race MP1 rating on the race score screen (or `0`)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("racescore_rating") or {}
        crop = extra.get("crop", (400, 782, 760, 825))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            replace_newlines=True,
            record_name="racescore_rating",
        ).replace("4,", "1").replace(",", "")
        matches = re.findall(r"\d{4}", text)
        return int(matches[0]) if matches else 0

    def get_reward_multiple(self, snapshot: FrameSnapshot | None = None) -> int:
        """Read ad-bonus reward multiplier `X3`..`X20` (default `1`)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("reward_multiple") or {}
        crop = extra.get("crop", (768, 756, 1013, 869))
        max_val = int(extra.get("max_value", 20))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="reward_multiple",
        ).upper().replace("X ", "X")
        matches = re.findall(r"X(\d+)", text)
        if not matches:
            return 1
        val = int(matches[0])
        return val if 0 < val <= max_val else 1

    def get_single_credit(self, snapshot: FrameSnapshot | None = None) -> int:
        """Read single-race earned credits on reward screen (or `0`)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("single_credit") or {}
        crop = extra.get("crop", (146, 780, 413, 830))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="single_credit",
        ).replace(",", "")
        matches = re.findall(r"\d+", text)
        return int(matches[0]) if matches else 0

    def get_currency(self, snapshot: FrameSnapshot | None = None) -> tuple[int, int]:
        """Read top-bar `(credits, tokens)` pair at `(1250, 0, 1550, 50)` (or `(0, 0)`)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("currency") or {}
        crop = extra.get("crop", (1250, 0, 1550, 50))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            replace_newlines=True,
            record_name="currency",
        ).replace(",", "").replace(".", "")
        nums = re.findall(r"[0-9]+", text)
        if len(nums) < 2:
            return (0, 0)
        return (int(nums[-2]), int(nums[-1]))

    def get_defence_score(self, snapshot: FrameSnapshot | None = None) -> int:
        """Read and sum Gauntlet/Clash opponent defense scores across `(232, 520, 1690, 561)`."""
        extra = (self.raw_config.get("extra_crops") or {}).get("defence_score") or {}
        crop = extra.get("crop", (232, 520, 1690, 561))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="defence_score",
        ).replace(",", "").replace(".", "")
        nums = [int(n) for n in re.findall(r"\d+", text)]
        return sum(nums)

    def get_daily_event(self, snapshot: FrameSnapshot | None = None) -> str:
        """Read two-band daily event banner text (`(130,200,1200,250)` + `(130,250,1200,300)`)."""
        snap = self._acquire_snapshot(snapshot)
        extra = (self.raw_config.get("extra_crops") or {}).get("daily_event") or {}
        crops = extra.get("crops") or ((130, 200, 1200, 250), (130, 250, 1200, 300))
        parts = [
            self.read_region(
                snapshot=snap,
                crop=crop,
                single_line=True,
                grayscale=True,
                replace_newlines=True,
                record_name=f"daily_event:{idx}",
            ).strip()
            for idx, crop in enumerate(crops)
        ]
        return " ".join(p for p in parts if p)

    def get_special_event(self, snapshot: FrameSnapshot | None = None) -> str:
        """Read special event tile text at `(650, 100, 1850, 850)`."""
        extra = (self.raw_config.get("extra_crops") or {}).get("special_event") or {}
        crop = extra.get("crop", (650, 100, 1850, 850))
        return self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=False,
            grayscale=True,
            replace_newlines=True,
            record_name="special_event",
        )

    def get_player_info(self, snapshot: FrameSnapshot | None = None) -> dict[str, str]:
        """Read `(player_name, club_name)` from the profile/lobby banner."""
        snap = self._acquire_snapshot(snapshot)
        extras = self.raw_config.get("extra_crops") or {}
        p_crop = (extras.get("player_name") or {}).get("crop", (680, 555, 1200, 610))
        c_crop = (extras.get("club_name") or {}).get("crop", (1270, 555, 1700, 610))
        return {
            "player_name": self.read_region(snap, p_crop, single_line=True, replace_newlines=True, record_name="player_name").strip(),
            "club_name": self.read_region(snap, c_crop, single_line=True, replace_newlines=True, record_name="club_name").strip(),
        }

    def get_mp2_player_info(self, snapshot: FrameSnapshot | None = None) -> dict[str, str]:
        """Read MP2 player name banner at `(266, 464, 557, 503)`."""
        extras = self.raw_config.get("extra_crops") or {}
        crop = (extras.get("mp2_player_name") or {}).get("crop", (266, 464, 557, 503))
        name = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            replace_newlines=True,
            record_name="mp2_player_name",
        ).strip()
        return {"player_name": name}

    def is_rank_limit(self, snapshot: FrameSnapshot | None = None) -> bool:
        """Return True if the selected car's rank is strictly below the stage's required rank."""
        snap = self._acquire_snapshot(snapshot)
        extras = self.raw_config.get("extra_crops") or {}
        req_crop = (extras.get("rank_required") or {}).get("crop", (1460, 150, 1730, 180))
        cur_crop = (extras.get("rank_current") or {}).get("crop", (1460, 180, 1730, 230))
        req_text = self.read_region(snap, req_crop, single_line=True, replace_newlines=True, record_name="rank_required")
        req_nums = re.findall(r"\d+", req_text)
        if not req_nums:
            return False
        cur_text = self.read_region(snap, cur_crop, single_line=True, replace_newlines=True, record_name="rank_current")
        cur_nums = re.findall(r"\d+", cur_text)
        if not cur_nums:
            return False
        return int(cur_nums[0]) < int(req_nums[0])

    def get_stage(self, snapshot: FrameSnapshot | None = None) -> int:
        """Read current stage number (e.g. `阶段 3` or `STAGE 3`) from the header, or `-1`."""
        text = self.read_region(
            snapshot=snapshot,
            crop=(59, 77, 408, 123),
            single_line=True,
            grayscale=True,
            replace_newlines=True,
            record_name="stage",
        )
        m = re.search(r"(?:阶段|STAGE)\s*(\d+)", text.upper())
        if m:
            return int(m.group(1))
        nums = re.findall(r"\d+", text)
        return int(nums[0]) if nums else -1

    def get_showroom_feature(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        text: str | None = None,
    ) -> str:
        """Detect the active Showroom car feature key from OCR text (or `''`)."""
        source = text if text is not None else self.get_full_text(snapshot=snapshot)
        upper = source.upper()
        for key, car_name in SHOWROOM_FEATURE_CAR_MAPPING.items():
            if key.upper() in upper or car_name.upper() in upper:
                return key
        return ""

    # ---- Feature-aware event predicates ----

    def is_carhunt_page(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        feature: str | None = None,
        config: Any = None,
    ) -> bool:
        """Verify we are on the configured Car Hunt page (excluding Riot/`暴乱`)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("carhunt_page") or {}
        crop = extra.get("crop", (158, 107, 1300, 160))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=True,
            grayscale=True,
            edge_check=True,
            replace_newlines=True,
            record_name="is_carhunt_page",
        )
        feat = feature if feature is not None else _extract_config_feature(config or self.config, "carhunt", "寻车")
        if feat:
            return (feat in text) and ("暴乱" not in text or "暴乱" in feat)
        upper = text.upper()
        return (("寻车" in text) or ("CAR HUNT" in upper)) and ("暴乱" not in text and "RIOT" not in upper)

    def is_car_hunt(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        feature: str | None = None,
        config: Any = None,
    ) -> bool:
        """Verify daily event carousel tile is the configured Car Hunt (excluding `暴乱`)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("car_hunt") or {}
        crop = extra.get("crop", (100, 200, 1000, 300))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=False,
            grayscale=True,
            replace_newlines=True,
            record_name="is_car_hunt",
        )
        feat = feature if feature is not None else _extract_config_feature(config or self.config, "carhunt", "寻车")
        if feat:
            return (feat in text) and ("暴乱" not in text or "暴乱" in feat)
        upper = text.upper()
        return (("寻车" in text) or ("CAR HUNT" in upper)) and ("暴乱" not in text and "RIOT" not in upper)

    def is_legendary_hunt(self, snapshot: FrameSnapshot | None = None) -> bool:
        """Verify daily event tile is Legendary Hunt (excluding Riot/`暴乱`)."""
        extra = (self.raw_config.get("extra_crops") or {}).get("legendary_hunt") or {}
        crop = extra.get("crop", (100, 200, 1000, 350))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=False,
            grayscale=True,
            replace_newlines=True,
            record_name="is_legendary_hunt",
        )
        return bool(
            re.search(r"LEGENDARY HUNT(?!\sRIOT)", text.upper())
            or ("传奇寻车" in text and "暴乱" not in text)
        )

    def is_custom_event(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        feature: str | None = None,
        config: Any = None,
    ) -> bool:
        """Verify event tile matches configured custom event feature (supports `.`-separated parts or regex)."""
        feat = feature if feature is not None else _extract_config_feature(config or self.config, "custom", "自定义")
        if not feat:
            return False
        extra = (self.raw_config.get("extra_crops") or {}).get("custom_event") or {}
        crop = extra.get("crop", (100, 200, 1000, 350))
        text = self.read_region(
            snapshot=snapshot,
            crop=crop,
            single_line=False,
            grayscale=True,
            replace_newlines=True,
            record_name="is_custom_event",
        )
        if feat in text or re.search(feat, text):
            return True
        parts = [p for p in feat.split(".") if p]
        return bool(parts) and all(p in text for p in parts)

    def is_special_hunt(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        feature: str | None = None,
        config: Any = None,
    ) -> bool:
        """Verify full screen contains the configured Special Hunt feature."""
        feat = feature if feature is not None else _extract_config_feature(config or self.config, "special_hunt", "特殊寻车")
        if not feat:
            return False
        text = self.get_full_text(snapshot=snapshot)
        return bool(feat in text or re.search(feat, text))

    # ---- Pixel-based screen & UI indicator helpers (auto-scaled from 1080p) ----

    def is_black_screen(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        threshold: int = 30,
        ratio: float = 0.98,
    ) -> bool:
        """Return True if the frame is effectively a black screen (>=98% pixels <= 30)."""
        snap = self._acquire_snapshot(snapshot)
        px_cfg = (self.raw_config.get("pixel_checks") or {}).get("black_screen") or {}
        margin = float(px_cfg.get("crop_margin", 0.08))
        sz = px_cfg.get("sample_size", (80, 45))
        return is_black_screen(
            snap,
            threshold=threshold,
            ratio=ratio,
            crop_margin=margin,
            sample_size=(int(sz[0]), int(sz[1])),
        )

    def get_home_section(self, snapshot: FrameSnapshot | None = None) -> str | None:
        """Detect which bottom-bar home tab is currently highlighted by its white indicator pixel."""
        snap = self._acquire_snapshot(snapshot)
        cfg = (self.raw_config.get("pixel_checks") or {}).get("home_sections") or {}
        min_rgb = int(cfg.get("min_rgb", 250))
        sections = (
            ("legend_pass", cfg.get("legend_pass", (603, 954))),
            ("daily_events", cfg.get("daily_events", (1169, 954))),
            ("special_events", cfg.get("special_events", (880, 954))),
            ("multi_player", cfg.get("multi_player", (1421, 954))),
            ("career", cfg.get("career", (321, 954))),
        )
        for name, pt in sections:
            rgb = sample_rgb_1080p(snap, int(pt[0]), int(pt[1]))
            if all(c >= min_rgb for c in rgb):
                return name
        return None

    def is_mp1_reset(self, snapshot: FrameSnapshot | None = None) -> bool:
        """Return True if MP1 car-list reset indicator pixel `(1184, 201)` is dark (`< 20`)."""
        snap = self._acquire_snapshot(snapshot)
        cfg = (self.raw_config.get("pixel_checks") or {}).get("mp1_reset") or {}
        pt = cfg.get("point", (1184, 201))
        max_rgb = int(cfg.get("max_rgb", 20))
        rgb = sample_rgb_1080p(snap, int(pt[0]), int(pt[1]))
        return all(c < max_rgb for c in rgb)

    def prix_pack_focus(self, snapshot: FrameSnapshot | None = None) -> bool:
        """Return True if Grand Prix pack tab focus pixel `(800, 94)` is white (`>= 250`)."""
        snap = self._acquire_snapshot(snapshot)
        cfg = (self.raw_config.get("pixel_checks") or {}).get("prix_pack_focus") or {}
        pt = cfg.get("point", (800, 94))
        min_rgb = int(cfg.get("min_rgb", 250))
        rgb = sample_rgb_1080p(snap, int(pt[0]), int(pt[1]))
        return all(c >= min_rgb for c in rgb)

    def get_reset_points(
        self,
        snapshot: FrameSnapshot | None = None,
    ) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
        """Sample the two garage left-top reset check RGB pixels `(55, 540)` and `(55, 640)`."""
        snap = self._acquire_snapshot(snapshot)
        cfg = (self.raw_config.get("pixel_checks") or {}).get("car_reset_points") or {}
        p1 = (cfg.get("primary") or {}).get("point", (55, 540))
        p2 = (cfg.get("secondary") or {}).get("point", (55, 640))
        return (
            sample_rgb_1080p(snap, int(p1[0]), int(p1[1])),
            sample_rgb_1080p(snap, int(p2[0]), int(p2[1])),
        )

    def is_car_reseted(self, snapshot: FrameSnapshot | None = None) -> bool:
        """Return True if the garage cursor is at the leftmost reset position."""
        snap = self._acquire_snapshot(snapshot)
        cfg = (self.raw_config.get("pixel_checks") or {}).get("car_reset_points") or {}
        prim = cfg.get("primary") or {}
        sec = cfg.get("secondary") or {}
        p1 = prim.get("point", (55, 540))
        rgb1_target = tuple(int(v) for v in prim.get("rgb", (41, 7, 101)))
        tol1 = int(prim.get("tolerance", 15))
        p2 = sec.get("point", (55, 640))
        rgb2_target = tuple(int(v) for v in sec.get("rgb", (33, 3, 81)))
        tol2 = int(sec.get("tolerance", 15))

        rgb1 = sample_rgb_1080p(snap, int(p1[0]), int(p1[1]))
        if all(abs(c - t) < tol1 for c, t in zip(rgb1, rgb1_target)):
            return True
        rgb2 = sample_rgb_1080p(snap, int(p2[0]), int(p2[1]))
        return all(abs(c - t) < tol2 for c, t in zip(rgb2, rgb2_target))

    def is_stage_finished(
        self,
        snapshot: FrameSnapshot | None = None,
        *,
        use_zh: bool = True,
    ) -> bool:
        """Return True if the stage completion green badge (`R>100, G>200, B<50`) is visible."""
        snap = self._acquire_snapshot(snapshot)
        cfg = (self.raw_config.get("pixel_checks") or {}).get("stage_finished") or {}
        pt = cfg.get("zh_point", (215, 95)) if use_zh else cfg.get("en_point", (260, 95))
        min_r = int(cfg.get("min_r", 100))
        min_g = int(cfg.get("min_g", 200))
        max_b = int(cfg.get("max_b", 50))
        r, g, b = sample_rgb_1080p(snap, int(pt[0]), int(pt[1]))
        return r > min_r and g > min_g and b < max_b

    def has_road_sign(self, snapshot: FrameSnapshot | None = None) -> bool:
        """Return True if either in-race road-sign contrast pair (white >250 next to dark <30) is active."""
        snap = self._acquire_snapshot(snapshot)
        cfg = (self.raw_config.get("pixel_checks") or {}).get("road_sign") or {}
        pairs = cfg.get("pairs") or (((808, 200), (815, 200)), ((1038, 200), (1048, 200)))
        w_min = int(cfg.get("white_min", 250))
        d_max = int(cfg.get("dark_max", 30))
        for p_white, p_dark in pairs:
            rgb_w = sample_rgb_1080p(snap, int(p_white[0]), int(p_white[1]))
            rgb_d = sample_rgb_1080p(snap, int(p_dark[0]), int(p_dark[1]))
            if all(c > w_min for c in rgb_w) and all(c < d_max for c in rgb_d):
                return True
        return False
